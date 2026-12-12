from datetime import date, timedelta
from types import SimpleNamespace
from app.services.cashflow_calendar import forecast

TODAY = date(2026, 12, 12)
END = TODAY + timedelta(days=30)


def events(**changes):
    fields = dict(type='bond', ticker='B', name='Bond', quantity=2, nominal=1000,
                  current_value=997.6, next_coupon_date=END, maturity_date=END,
                  coupon=35.4, coupon_period=182)
    return forecast([SimpleNamespace(**(fields | changes))], TODAY, END)


def test_discounted_bond_redeems_at_face_with_last_coupon():
    assert [(e['type'], e['amount']) for e in events()] == [('coupon', 70.8), ('maturity', 2000)]


def test_missing_nominal_is_not_market_price():
    assert events(nominal=None)[-1]['amount'] is None


def test_missing_period_keeps_one_known_coupon():
    assert len(events(coupon_period=None, maturity_date=None)) == 1


def test_unknown_floater_not_carried_forward():
    assert [e['amount'] for e in events(next_coupon_date=TODAY, coupon_period=30,
            is_floater=True)] == [70.8, None, 2000]


def test_stale_dates_and_inclusive_boundaries():
    rows = events(next_coupon_date=TODAY - timedelta(days=600), coupon_period=30,
                  maturity_date=None, offer_date=TODAY, buyback_date=END)
    assert [e['type'] for e in rows] == ['coupon', 'offer', 'buyback', 'coupon']
    assert rows[0]['estimated'] and rows[0]['date'] == TODAY.isoformat()


def test_empty_expired_or_not_bond():
    assert not events(quantity=0)
    assert not events(type='stock')
    assert not events(maturity_date=TODAY - timedelta(days=1))
