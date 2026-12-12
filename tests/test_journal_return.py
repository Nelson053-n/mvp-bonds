from datetime import date
from types import SimpleNamespace
import pytest
from app.services.accounting_service import journal_xirr, summarize


def op(kind, amount, year=2025, item=None):
    return dict(kind=kind, amount_minor=amount, event_date=f'{year}-01-01',
                item_id=item, quantity='1' if item else None)


@pytest.mark.parametrize('assets,expected', [(11000, 10), (10000, 0), (8000, -20)])
def test_one_year(assets, expected):
    assert journal_xirr([op('deposit', 10000)], assets, date(2026, 1, 1)) == expected


def test_extra_deposit_and_withdrawal():
    ops = [op('deposit', 10000), op('deposit', 5000, 2026), op('withdraw', 1000, 2027)]
    assert journal_xirr(ops, 16600, date(2027, 1, 1)) == 10


def test_inconclusive():
    ops = [op('deposit', 10000)]
    assert journal_xirr(ops, 10000, date(2025, 1, 1)) is None
    assert journal_xirr(ops, 10000, date(2024, 1, 1)) is None
    ops += [op('withdraw', 23000, 2026), op('deposit', 13200, 2027)]
    assert journal_xirr(ops, 0, date(2027, 1, 1)) is None


def test_internal_payments_not_double_counted():
    ops = [op('opening', 10000, item=1), op('coupon', 1200, item=1), op('fee', 200)]
    row = SimpleNamespace(id=1, no_market_data=False, current_value=105)
    totals = summarize(ops, [row])
    assert totals['price_result'] == 5
    assert totals['result'] == totals['price_result'] + totals['coupons'] - totals['fees'] == 15
    assert journal_xirr(ops, 11500, date(2026, 1, 1)) == 15
    row.no_market_data = True
    assert summarize(ops, [row])['xirr_pct'] is None
