from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.services import calendar_exchange as api
from app.services.cashflow_calendar import monthly

DAY = date(2026, 12, 1)


def bond(**changes):
    return SimpleNamespace(**(dict(type='bond', id=1, ticker='X', name='X', quantity=2,
        face_unit='SUR', nominal=1000, maturity_date=date(2027, 1, 20), next_coupon_date=DAY,
        coupon=10, coupon_period=30) | changes))


async def test_exchange_replaces_estimates(monkeypatch):
    fetch = AsyncMock(return_value=[dict(kind='coupon', date='2026-12-02', value=5),
        dict(kind='coupon', date='2027-01-20', value=None),
        dict(kind='amortization', date='2026-12-02', value=300),
        dict(kind='amortization', date='2027-01-20', value=700)])
    monkeypatch.setattr(api, 'load_payments', fetch)
    monkeypatch.setattr(api, '_cache', {})
    plans, count = await api.exchange_plans([bond(), bond(), bond(source='custom', ticker='Y'),
                                             bond(face_unit='USD', ticker='Z')], DAY)
    assert count == 1 and fetch.await_count == 1
    rows = monthly([bond()], DAY, exchange=plans)['months']
    assert [m['maturity'] for m in rows[:2]] == [60000, 140000]
    assert sum(m['coupon'] for m in rows) == 1000 and rows[1]['unknown'] == 1
    await api.exchange_plans([bond()], DAY)
    assert fetch.await_count == 1


async def test_schedule_timeout(monkeypatch):
    import asyncio
    monkeypatch.setattr(api, '_cache', {})
    monkeypatch.setattr(api, 'load_payments', AsyncMock(side_effect=asyncio.TimeoutError))
    plans, count = await api.exchange_plans([bond()], DAY)
    assert plans == {} and count == 1
    assert monthly([bond()], DAY, exchange=plans) == monthly([bond()], DAY)
