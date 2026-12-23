"""Security regressions on synthetic accounts only."""
from concurrent.futures import ThreadPoolExecutor
import sqlite3
import time


from app.config import settings
from app.exceptions import ValidationError
from app.services.storage_service import storage_service as db


async def test_recovery_needs_current_password(client):
    r = await client.post('/auth/register', json={'username': 'fixture_owner', 'password': 'test-only-owner'})
    h = {'Authorization': 'Bearer ' + r.json()['access_token']}
    for route, data in [('/auth/change-email', {'email': 'demo@example.test'}),
                        ('/auth/me/telegram/link', {}), ('/auth/me/telegram', {'tg_chat_id': ''})]:
        resp = await client.post(route, headers=h, json={**data, 'current_password': 'incorrect'})
        assert resp.status_code == 403
    assert not db.get_user_by_id(r.json()['user_id'])['email']
    resp = await client.post('/auth/logout', headers={'origin': 'https://elsewhere.test'})
    assert resp.status_code == 403 and 'set-cookie' not in resp.headers


async def test_login_length(client):
    for path in ['/auth/login', '/auth/forgot-password']:
        r = await client.post(path, json={'username': 'x'*65, 'password': 'test-only'})
        assert r.status_code == 422


async def test_expired_metadata(client):
    pid = db.create_portfolio(1, 'private_test_name')
    db.update_portfolio(pid, share_token='expired-demo', share_expires_at=int(time.time()) - 1)
    r = await client.get('/share/expired-demo')
    assert r.status_code == 404 and 'private_test_name' not in r.text


def test_counter_upgrade():
    with sqlite3.connect(':memory:') as conn:
        conn.execute('CREATE TABLE rate_limits(key TEXT,window_start INTEGER,count INTEGER)')
        conn.execute("INSERT INTO rate_limits VALUES('login:demo',1200,3)")
        db._migration_v23(conn)
        db._migration_v23(conn)
        assert conn.execute('SELECT count,expires_at FROM rate_limits').fetchone() == (3, 1500)


def test_quota_serializes_writers(monkeypatch):
    monkeypatch.setattr(settings, 'max_items_per_portfolio', 1)
    pid = db.create_portfolio(1, 'limits')
    def add(i):
        try:
            return db.add_item(f'B{i}', 'bond', 1, 1, pid, source='tbank')
        except ValidationError:
            return None
    with ThreadPoolExecutor(max_workers=3) as executor:
        assert sum(bool(x) for x in executor.map(add, range(3))) == 1
    assert db.count_items(pid) == 1


async def test_csv_preflight_no_partial_write(client, auth_headers):
    pid = db.create_portfolio(1, 'csv-test')
    file = 'ticker,instrument_type,quantity,purchase_price\n' + ''.join(
        f'B{i},bond,1,10\n' for i in range(501))
    r = await client.post(f'/portfolios/{pid}/import', files={'file': ('f.csv', file)}, headers=auth_headers)
    assert r.status_code == 413 and db.count_items(pid) == 0


async def test_watch_cap(client, auth_headers):
    with db._connect() as conn:
        conn.executemany("INSERT INTO watchlist(user_id,ticker,instrument_type,created_at) VALUES(1,?,'bond','2026-01-01')",
                         [(f'DEMO{i}',) for i in range(100)])
    try:
        r = await client.post('/watchlist', headers=auth_headers, json={'ticker': 'MORE'})
        assert r.status_code == 409
    finally:
        with db._connect() as conn:
            conn.execute("DELETE FROM watchlist WHERE user_id=1 AND ticker LIKE 'DEMO%'")


def test_portfolio_quota_locked(monkeypatch):
    uid = db.create_user('capacity_fixture', 'unusable')
    db.set_user_pro(uid, False)
    monkeypatch.setattr(settings, 'free_max_portfolios', 1)

    def create(idx):
        try:
            return db.create_portfolio(uid, f'limit-{idx}', enforce_limit=True)
        except ValidationError:
            return None

    with ThreadPoolExecutor(max_workers=3) as executor:
        assert sum(bool(x) for x in executor.map(create, range(3))) == 1
    assert db.count_portfolios(uid) == 1


async def test_archive_rollback_over_limit(client, auth_headers):
    pid = db.create_portfolio(1, 'archive cap')
    db.set_user_pro(1, True)
    with db._connect() as conn:
        conn.executemany("INSERT INTO alert_archive(user_id, scope, event_key, message) VALUES(1,?,?,?)",
                         [(str(pid), str(i), 'test') for i in range(1000)])
    try:
        resp = await client.post(f'/portfolios/{pid}/alert-journal', headers=auth_headers,
                                 json=[{'key': 'overflow', 'text': 'test'}])
        assert resp.status_code == 409
        with db._connect() as conn:
            assert conn.execute("SELECT COUNT(*) FROM alert_archive WHERE scope=?", (str(pid),)).fetchone()[0] == 1000
    finally:
        with db._connect() as conn:
            conn.execute("DELETE FROM alert_archive WHERE scope=?", (str(pid),))


async def test_unknown_bond_uses_local_catalog_only(client, monkeypatch):
    from app.api import bond_pages
    from unittest.mock import AsyncMock
    monkeypatch.setattr(bond_pages, '_catalog_bonds', AsyncMock(return_value=[
        {'ticker': 'A', 'board': 'TQOB'}, {'ticker': 'B', 'board': 'TQCB'}]))
    remote = AsyncMock()
    monkeypatch.setattr(bond_pages.moex_service, 'get_bond_snapshot', remote)
    assert (await client.get('/bond/RU0000001234')).status_code == 404
    remote.assert_not_called()


async def test_waitlist_quota(client):
    statuses = [(await client.post('/waitlist', json={'email': f'demo{i}@example.test'})).status_code
                for i in range(11)]
    assert statuses[-1] == 429


async def test_paid_calls_bounded(monkeypatch):
    from app.services.llm_service import LLMService
    from unittest.mock import AsyncMock
    svc = LLMService()
    monkeypatch.setattr(LLMService, 'real_ai_available', property(lambda _: True))
    monkeypatch.setattr(db, 'check_rate_limit', lambda *args: False)
    monkeypatch.setattr(svc, '_stub_validate', lambda _: 'local')
    remote = AsyncMock()
    monkeypatch.setattr(svc, '_openai_validate', remote)
    assert await svc.validate_instrument(None) == 'local'
    remote.assert_not_called()


async def test_payment_quota_precedes_provider(client, auth_headers, monkeypatch):
    from app.api import billing
    from unittest.mock import AsyncMock
    monkeypatch.setattr(billing.yookassa_service, 'enabled', lambda: True)
    monkeypatch.setattr(billing.settings, 'pro_purchase_enabled', True)
    monkeypatch.setattr(db, 'check_rate_limit', lambda *args: False)
    provider = AsyncMock()
    monkeypatch.setattr(billing.yookassa_service, 'create_payment', provider)
    r = await client.post('/billing/create', headers=auth_headers, json={'plan': 'month'})
    assert r.status_code == 429
    provider.assert_not_called()


async def test_throttled_share_preserves_previous_link(client, auth_headers, monkeypatch):
    pid = db.create_portfolio(1, 'sharing')
    db.update_portfolio(pid, share_token='previous-synthetic-link')
    monkeypatch.setattr(db, 'check_rate_limit', lambda *args: False)
    r = await client.post(f'/portfolios/{pid}/share', headers=auth_headers, json={'password': 'test-only-pass'})
    assert r.status_code == 429
    assert db.get_portfolio(pid)['share_token'] == 'previous-synthetic-link'


def test_concurrent_reset_misses_charged():
    uid = db.create_user('synthetic_reset_owner', 'unused')
    now = int(time.time())
    db.insert_password_reset_code('827391', uid, now+900)
    with ThreadPoolExecutor(max_workers=5) as executor:
        assert list(executor.map(lambda i: db.consume_password_reset_code('invalid', uid, now), range(5))) == [None]*5
    assert db.consume_password_reset_code('827391', uid, now) is None


async def test_partial_catalog_has_bounded_fallback(client, monkeypatch):
    from app.api import bond_pages
    from collections import deque
    from unittest.mock import AsyncMock
    monkeypatch.setattr(bond_pages, '_catalog_fallbacks', deque([time.monotonic()] * 12))
    monkeypatch.setattr(bond_pages, '_catalog_bonds', AsyncMock(return_value=[]))
    remote = AsyncMock()
    monkeypatch.setattr(bond_pages.moex_service, 'get_bond_snapshot', remote)
    assert (await client.get('/bond/RU0000001235')).status_code == 503
    remote.assert_not_called()
