from test_tbank_reconciliation import broker, trade, position
from test_bond_pages import _make_snapshot
from app.api import portfolios, tbank
from app.services.moex_service import moex_service
from app.services.llm_service import llm_service
from datetime import date, timedelta
from unittest.mock import AsyncMock
import pytest


@pytest.fixture
def test_db_path(tmp_path, monkeypatch):
    """Keep imported portfolios and cache IDs local to this case."""
    from app.services.cache_service import cache_service

    monkeypatch.setattr(cache_service, "_caches", {})
    return str(tmp_path / "journal.db")


def op(t, k, h, amount=0):
    return trade(k, h, ticker=t, figi="F-" + t, payment={"units": str(amount), "currency": "rub"})


@pytest.mark.parametrize("rebuy", [False, True])
async def test_report(broker, client, auth_headers, monkeypatch, rebuy):
    b = broker
    monkeypatch.setattr(portfolios, "user_is_pro", lambda _: True)
    b.db.set_user_pro(1, True)
    monkeypatch.setattr(portfolios.cbr_service, "get_key_rate", AsyncMock(return_value=10))
    monkeypatch.setattr(llm_service, "generate_comment", AsyncMock(return_value="test"))

    async def quote(ticker):
        return _make_snapshot(ticker=ticker, next_coupon_date=date.today() + timedelta(days=10), coupon=25)

    monkeypatch.setattr(moex_service, "get_bond_snapshot", quote)
    t = "A" if rebuy else "B"
    b.snapshot["positions"].append(position(t))
    old = [op("A", "BUY", -12), op("A", "COUPON", -10, 700 if rebuy else 400), op("A", "SELL", -8)]
    fresh = [op(t, "BUY", -6), op(t, "COUPON", -2, 300 if rebuy else 600)]
    b.journal["items"] = fresh
    imported = await client.post(
        "/tbank/import",
        headers=auth_headers,
        json=dict(token="synthetic-token", account_id="account", bonds_only=True),
    )
    assert imported.status_code == 200, imported.text
    ip = imported.json()["portfolio_id"]
    assert [i["ticker"] for i in b.db.get_tbank_items(ip)] == [t] and not b.db.get_tbank_coupons(ip)
    base = None

    async def report(stage):
        nonlocal base

        async def get(path):
            r = await client.get(f"/portfolios/{b.pid}/" + path, headers=auth_headers)
            assert r.status_code == 200, r.text
            return r.json()

        table = await get("table")
        rows = table["items"]
        extra = await get("analytics-extra?calendar=true")
        assert len(rows) == 1 and rows[0]["ticker"] == t
        row = rows[0]
        state = (
            [(r["id"], r["ticker"], r["quantity"], r["purchase_price"], r["current_value"]) for r in rows],
            extra["free_cash_rub"],
            extra["events"],
            extra["calendar"],
        )
        assert (
            row["quantity"] * row["purchase_price"] == 9000
            and state[1] == 12
            and any(e["type"] == "coupon" and e["amount"] == 250 for e in state[2])
        ), state[:3]
        if not base:
            base = state
        assert state == base
        assert table["closed_coupons"] == (0 if rebuy or stage == "start" else 400)
        assert row["realized_coupons"] + table["closed_coupons"] == extra["realized_coupons"]
        assert round(row["full_profit"] + table["closed_coupons"], 2) == round(
            row["profit"] + row["aci"] * row["quantity"] + extra["realized_coupons"], 2
        )
        return extra["realized_coupons"]

    assert (await b.sync())["ok"]
    assert await report("start") == (300 if rebuy else 600)
    for stage, ops in [
        ("full", old + fresh),
        ("repeat", old + fresh),
        ("recent", fresh),
        ("recent-repeat", fresh),
        ("empty", []),
    ]:
        b.journal["items"] = ops
        res = await b.sync()
        assert res["ok"]
        assert not res["removed_candidates"]
        total = await report(stage)
        assert total == 1000

    # Begin a fresh manual sync window after the six initial requests.
    with b.db._connect() as conn:
        conn.execute("DELETE FROM rate_limits WHERE key LIKE 'broker-sync%'")
    # A genuinely new receipt and a replay of just that operation.
    b.journal["items"] = [op(t, "COUPON", -1, 50)]
    for stage in ["delta", "delta-repeat"]:
        assert (await b.sync())["ok"]
        assert await report(stage) == 1050
    b.journal["items"] = [old[1], old[1]]
    assert not (await b.sync())["ok"]
    assert await report("invalid-page") == 1050


async def test_lifecycle(broker, client, auth_headers, monkeypatch):
    b = broker
    monkeypatch.setattr(portfolios, "user_is_pro", lambda _: True)
    monkeypatch.setattr(portfolios.cbr_service, "get_key_rate", AsyncMock(return_value=10))
    monkeypatch.setattr(llm_service, "generate_comment", AsyncMock(return_value="test"))
    monkeypatch.setattr(moex_service, "get_bond_snapshot", AsyncMock(return_value=_make_snapshot(ticker="A")))

    async def seen():
        r = await client.get(f"/portfolios/{b.pid}/analytics-extra", headers=auth_headers)
        assert r.status_code == 200
        return r.json()["realized_coupons"]

    b.snapshot["positions"].append(position("A"))
    ops = [op("A", "BUY", -12), op("A", "COUPON", -10, 700)]
    b.journal["items"] = ops
    assert (await b.sync())["ok"]
    assert await seen() == 700
    b.db.update_sync_status(b.pid, b.seen, None)
    b.db.update_operations_sync_at(b.pid, b.seen)
    b.snapshot["positions"].pop()
    ops.append(op("A", "SELL", -3))
    assert (await b.sync())["removed"] == 1
    assert b.db.get_tbank_items(b.pid) == [] and b.coupons()[0][0] == 700
    assert await seen() == 700
    table = (await client.get(f"/portfolios/{b.pid}/table", headers=auth_headers)).json()
    assert table == {"items": [], "closed_coupons": 700, "redemption_profit": 0, "sales_profit": 0}
    monkeypatch.setattr(b.db, "get_portfolios", lambda _: [{"id": b.pid, "name": "isolated"}])

    async def grouped():
        return (await client.get("/portfolios/all/table?group=ticker", headers=auth_headers)).json()

    assert (await grouped())["closed_coupons"] == 700
    b.snapshot["positions"].append(position("A"))
    ops.extend([op("A", "BUY", -2), op("A", "COUPON", -1, 300)])
    for _ in range(2):
        assert (await b.sync())["ok"]
        assert len(b.db.get_tbank_items(b.pid)) == 1 and await seen() == 1000
    assert (await grouped())["closed_coupons"] == 0


@pytest.mark.parametrize(
    "bad", ["currency", "fraction", "future", "changed", "no_figi", "wrong_account", "zero", "incomplete"]
)
async def test_invalid_page_is_atomic(broker, bad):
    b = broker
    valid = op("A", "COUPON", -2, 12)
    valid["payment"]["nano"] = 340000000
    b.journal["items"] = [valid]
    assert (await b.sync())["ok"]
    assert b.db.closed_coupon_total(b.pid) == 12.34
    invalid = op("B", "COUPON", -1, 35)
    if bad == "currency":
        invalid["payment"]["currency"] = ""
    if bad == "fraction":
        invalid["payment"]["nano"] = 1
    if bad == "future":
        invalid = op("B", "COUPON", 1, 15)
    if bad == "changed":
        invalid = dict(valid, payment={"currency": "rub", "units": "13"})
    if bad == "no_figi":
        invalid.pop("figi")
    if bad == "wrong_account":
        invalid["brokerAccountId"] = "other"
    if bad == "zero":
        invalid["payment"]["units"] = "0"
    if bad == "incomplete":
        b.journal["hasNext"] = True
    b.journal["items"] = [op("C", "COUPON", -4, 100), invalid]
    assert not (await b.sync())["ok"]
    assert b.db.closed_coupon_total(b.pid) == 12.34


async def test_scope_and_cascade(broker):
    b = broker
    b.journal["items"] = [op("A", "COUPON", -1, 42)]
    assert (await b.sync())["ok"]
    other = b.db.create_portfolio(1, "different")
    b.db.upsert_sync_config(other, "fake", "test", "other", True)
    with pytest.raises(ValueError):
        b.db.merge_coupon_events(other, "account", [])
    b.db.merge_coupon_events(other, "other", [("-1", "F-A", "2026-01-01T00:00:00+00:00", "rub", 500)])
    assert b.db.closed_coupon_total(other) == 5
    assert b.db.closed_coupon_total(b.pid) == 42
    with b.db._connect() as conn:
        conn.execute("DELETE FROM portfolios WHERE id=?", (other,))
        assert not conn.execute("SELECT 1 FROM tbank_coupon_events WHERE portfolio_id=?", (other,)).fetchone()


async def test_fx_receipts_are_not_rubles(broker):
    b = broker
    foreign = op("A", "COUPON", -3, 100)
    foreign["payment"]["currency"] = "cny"
    b.journal["items"] = [foreign, op("B", "COUPON", -2, 75)]
    for _ in range(2):
        assert (await b.sync())["ok"]
        assert b.db.closed_coupon_total(b.pid) == 75
        assert b.db.currency_overrides(b.pid) == {"F-A": 0.0}
    b.snapshot["positions"].append(position("A"))
    b.journal["items"] = []
    assert (await b.sync())["ok"]
    assert b.db.get_tbank_coupons(b.pid)["F-A"]["coupons_total"] == 0


def test_upgrade_v19_preserves_totals_without_inventing_operations(tmp_path):
    from app.services.storage_service import StorageService

    db = StorageService.__new__(StorageService)
    db.db_path = tmp_path / "upgrade.db"
    db._ensure_db()
    db.upsert_tbank_coupons(1, "F-A", 123.45, None)
    with db._connect() as conn:
        conn.execute("DROP TABLE tbank_coupon_events")
        db._set_schema_version(conn, 19)
    db._ensure_db()
    db._ensure_db()
    assert not db.has_coupon_events(1)
    assert db.get_tbank_coupons(1)["F-A"]["coupons_total"] == 123.45


async def test_two_pages_repeat_and_same_value_distinct_operations(broker):
    b = broker
    first = op("A", "COUPON", -3, 150)
    second = dict(first, id="distinct")
    b.journal = {"items": [first], "hasNext": True, "nextCursor": "page-2"}
    b.page2 = {"items": [second], "hasNext": False}
    for _ in range(2):
        assert (await b.sync())["ok"]
        assert b.db.closed_coupon_total(b.pid) == 300
    b.page2["items"] = [first]
    assert not (await b.sync())["ok"]
    assert b.db.closed_coupon_total(b.pid) == 300


async def test_coupon_alert_retry_once_and_rearm(broker, monkeypatch):
    from app.services import tbank_sync_service as sync

    b = broker
    send = AsyncMock(side_effect=[False, True, True])
    monkeypatch.setattr(sync.notification_service, "send_telegram", send)
    b.db.update_user_tg_chat_id(1, "12345")
    b.db.set_setting("tg_bot_token", "synthetic")
    coupon = op("A", "COUPON", -3, 45)
    b.journal["items"] = [coupon]
    assert (await b.sync())["coupon_status"] == "ok"
    b.journal["items"] = []
    for _ in range(3):
        result = await b.sync()
        assert result["coupon_status"] == "mismatch"
        assert "_coupon_check" not in result
        assert b.db.closed_coupon_total(b.pid) == 45
    assert send.await_count == 2
    assert send.await_args.args[1] == "12345"
    status = (await b.request("status")).json()
    assert status["coupon_check"]["status"] == "mismatch"
    assert status["coupon_warning"] == sync.COUPON_WARNINGS["mismatch"]
    b.journal["items"] = [coupon]
    assert (await b.sync())["coupon_status"] == "ok"
    assert not (await b.request("status")).json()["coupon_warning"]
    b.journal["items"] = []
    await b.sync()
    assert send.await_count == 3
    rows = b.db.coupon_history(b.pid)["items"]
    assert [r["notification"] for r in rows] == ["sent", "none", "suppressed", "sent", "failed", "none"]
    assert [r["mismatches"] for r in rows] == [1, 0, 1, 1, 1, 0]


async def test_coupon_duplicate_conflict_scope_and_window(broker):
    b = broker
    old = ("old", "F-Z", "2001-01-01T00:00:00+00:00", "rub", 123)
    b.db.merge_coupon_events(b.pid, "account", [old])
    one = op("A", "COUPON", -1, 20)
    b.journal["items"] = [one]
    assert (await b.sync())["coupon_status"] == "ok"
    b.journal["items"] = [one, one]
    assert (await b.sync())["coupon_status"] == "duplicate"
    b.journal["items"] = [dict(one, payment={"currency": "cny", "units": "20"})]
    assert (await b.sync())["coupon_status"] == "conflict"
    assert b.db.closed_coupon_total(b.pid) == 21.23
    b.journal["items"] = [one, dict(one, id="other")]
    assert (await b.sync())["coupon_status"] == "possible_duplicate"
    b.journal = None
    assert (await b.sync())["coupon_status"] == "unavailable"
    assert b.db.coupon_check_status(b.pid)["status"] == "possible_duplicate"
    rows = b.db.coupon_history(b.pid)["items"]
    assert [r["status"] for r in rows] == ["unavailable", "possible_duplicate", "conflict", "duplicate", "ok"]
    assert rows[1]["possible_duplicates"] == 1 and rows[0]["mismatches"] is None
    b.db.upsert_sync_config(b.pid, "fake", "test", "other", True)
    assert b.db.coupon_check_status(b.pid) is None


async def test_coupon_projection_mismatch_and_repair(broker, monkeypatch):
    b = broker
    b.snapshot["positions"].append(position("A"))
    b.journal["items"] = [op("A", "COUPON", -1, 20)]
    with monkeypatch.context() as patch:
        patch.setattr(b.db, "upsert_tbank_coupons", lambda *a: None)
        assert (await b.sync())["coupon_status"] == "projection"
    assert (await b.sync())["coupon_status"] == "ok"


async def test_history_api(broker, client, auth_headers, caplog):
    caplog.set_level("INFO")
    b = broker
    path = "/tbank/sync/coupon-history"

    async def get(**params):
        response = await client.get(path, params={"portfolio_id": b.pid, **params}, headers=auth_headers)
        assert "no-store" in response.headers["cache-control"]
        assert response.status_code == 200
        return response.json()

    assert (await get()) == {"items": [], "more": False}
    await b.sync()
    row, = (await get())["items"]
    assert row["checked_at"] and row["status"] == row["sync_status"] == "ok"
    assert row["mismatches"] == row["duplicates"] == row["possible_duplicates"] == 0
    assert row["source"] == "manual"
    for event in ("AUDIT tbank_sync:", "AUDIT coupon_check:"):
        assert any(event in msg and "source=manual" in msg for msg in caplog.messages)
    assert row["notification"] == "none"
    assert not {"account_id", "portfolio_id", "token", "chat_id"} & row.keys()
    assert (await client.get(path, params={"portfolio_id": b.pid})).status_code in (401, 403)
    for _ in range(20):
        b.db.save_coupon_history(b.pid, row["checked_at"], "unavailable", "error", {}, "failed", source="auto")
    page = await get()
    assert page["more"] and len(page["items"]) == 20
    assert page["items"][0]["duplicates"] is None
    assert await get(before=page["items"][-1]["id"]) == {"items": [row], "more": False}
    with pytest.raises(tbank.HTTPException) as exc:
        await tbank.coupon_history(tbank.Response(), b.pid, None, {"sub": -1})
    assert exc.value.status_code == 403


def test_history_source_migration_preserves_old_rows():
    import sqlite3
    from app.services.storage_service import storage_service

    with sqlite3.connect(":memory:") as conn:
        storage_service._migration_v22(conn)
        conn.execute("""INSERT INTO coupon_history(portfolio_id, checked_at, status, sync_status, notification)
                        VALUES(1, 'before', 'unavailable', 'error', 'none')""")
        for _ in range(2):
            storage_service._migration_v26(conn)
        assert conn.execute("SELECT checked_at, source, mismatches FROM coupon_history").fetchall() == [
            ("before", "unknown", None)
        ]
