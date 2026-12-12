from datetime import date
from types import SimpleNamespace
from app.services.cashflow_calendar import monthly
from app.api.portfolios import _with_calendar


def test_monthly():
    start = date(2026, 12, 31)
    bond = SimpleNamespace(type='bond', ticker='B', name='B', quantity=3, nominal=1000,
        next_coupon_date=start, coupon=10.55, coupon_period=30, is_floater=True,
        offer_date=start, maturity_date=date(2027, 1, 30))
    data = monthly([bond], start)
    m = data['months']
    assert len(m) == 36 and m[-1]['month'] == '2029-11'
    assert m[0]['coupon'] == 3165 and m[0]['offers'] == ['2026-12-31 B']
    assert m[1]['maturity'] == 300000 and m[1]['unknown'] == 1
    assert sum(x['coupon'] for x in m) == 3165
    assert sum(x['maturity'] for x in m) == 300000


def test_calendar_is_opt_in():
    assert _with_calendar({}, [], False) == {}
    assert len(_with_calendar({}, [], True)['calendar']['months']) == 36
