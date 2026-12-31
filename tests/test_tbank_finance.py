from datetime import datetime, timedelta, timezone
import pytest
from app.services.tbank_finance import report, xirr

A = datetime(2025, 1, 1, tzinfo=timezone.utc)
B = A + timedelta(days=365)


def op(kind, n, currency="rub"):
    return dict(id=kind, date=A.isoformat(), operation_type="OPERATION_TYPE_" + kind,
                instrumentType="bond", ticker="F", cash_flow=dict(units=n, currency=currency))


def calc(ops, cash=0, nav=110):
    return report(ops, dict(totalAmountPortfolio=dict(units=nav, currency="rub"), positions=[
        dict(instrumentType="currency", ticker="RUB000UTSTOM", quantity=dict(units=cash))]), A, B)


def test_principal_not_counted_as_external_income():
    r = calc([op("INPUT", 100), op("BUY", -100), op("BOND_REPAYMENT", 20)], 20)
    assert r["xirr"] == 10 and r["amortization"] == {"F": 20} and not r["gap"]


def test_withdrawal_and_loss():
    r = calc([op("INP_MULTI", 120), op("OUTPUT", -20)], 100, 90)
    assert r["xirr"] == -10 and r["withdrawals"] == 20


@pytest.mark.parametrize("other", [op("BUY", -99), op("TRANSFER", -100), op("BUY", -100, "usd")])
def test_refuse_unverified(other):
    r = calc([op("INPUT", 100), other])
    assert r["xirr"] is None and r["reasons"]


def test_duplicate():
    with pytest.raises(ValueError):
        calc([op("INPUT", 1)] * 2)


def test_sign_changes():
    assert xirr({A: -100, B: 230, B + timedelta(days=365): -132}) is None
