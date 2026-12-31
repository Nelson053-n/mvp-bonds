"""Read-only whole-account report. All internal cash flows are integer kopecks."""
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from math import fsum

from app.services.tbank_service import _ACCOUNTS_URL, _PORTFOLIO_URL, _instant

MSK = timezone(timedelta(hours=3))
INTERNAL = set("BUY SELL BUY_CARD SELL_CARD COUPON DIVIDEND DIVIDEND_TAX TAX TAX_CORRECTION "
               "BOND_TAX BOND_REPAYMENT BOND_REPAYMENT_FULL BROKER_FEE SERVICE_FEE MARGIN_FEE".split())


def minor(m):
    if not isinstance(m, dict) or not ("units" in m or "nano" in m):
        raise ValueError("Incomplete money value")
    return int((Decimal(m.get("units", 0)) * 100 + Decimal(m.get("nano", 0)) / 10**7)
               .quantize(Decimal(1), rounding=ROUND_HALF_UP))


def xirr(flows):
    """Only conventional flows: one sign change guarantees a unique root."""
    rows = sorted((day, v) for day, v in flows.items() if v)
    if len(rows) < 2 or rows[0][1] >= 0 or rows[-1][1] <= 0:
        return None
    if any(a > 0 > b for (_, a), (_, b) in zip(rows, rows[1:])):
        return None
    terms = [(amount, (day - rows[0][0]).days / 365) for day, amount in rows]

    def npv(rate):
        return fsum(v / (1 + rate) ** years for v, years in terms)

    low, high = -0.9999, 100.0
    if npv(low) < 0 or npv(high) > 0:
        return None
    for _ in range(80):
        mid = (low + high) / 2
        if npv(mid) > 0:
            low = mid
        else:
            high = mid
    return round(mid * 100, 3) if abs(npv(mid)) < 1 else None


def report(ops, snapshot, opened, now):
    flows, amort = Counter(), Counter()
    reasons, seen = set(), set()
    ledger = cash = deposits = withdrawals = 0
    for op in ops:
        stamp = _instant(op["date"])
        if not op["id"] or op["id"] in seen or not opened <= stamp <= now:
            raise ValueError("Invalid history")
        seen.add(op["id"])
        kind = op["operation_type"].removeprefix("OPERATION_TYPE_")
        payment = op.get("cash_flow") or {}
        if payment.get("currency", "").lower() != "rub":
            reasons.add("Есть операции не в рублях или без суммы")
            continue
        amount = minor(payment)
        ledger += amount
        if kind in {"INPUT", "INP_MULTI", "OUTPUT"}:
            if (kind == "OUTPUT") != (amount < 0) or not amount:
                raise ValueError("External flow sign")
            deposits += max(0, amount)
            withdrawals += max(0, -amount)
            flows[stamp.astimezone(MSK).date()] -= amount
        elif kind == "BOND_REPAYMENT" and op.get("instrumentType") == "bond":
            amort[op.get("ticker") or "Без тикера"] += amount
        elif kind not in INTERNAL:
            reasons.add("Есть переводы бумаг или нераспознанные операции")

    for pos in snapshot["positions"]:
        if pos["instrumentType"] == "currency":
            if pos.get("ticker") != "RUB000UTSTOM":
                reasons.add("На счёте есть другие валюты или металлы")
            else:
                cash += minor(pos["quantity"])
    value = snapshot.get("totalAmountPortfolio") or {}
    nav = minor(value) if value.get("currency", "").lower() == "rub" else None
    if nav is None or nav <= 0:
        reasons.add("Нет положительной оценки счёта в рублях")
    gap = ledger - cash
    if abs(gap) > 1:
        reasons.add("Денежный остаток не совпал с журналом. Сверьте выписку")
    day = now.astimezone(MSK).date()
    flows[day] += nav or 0
    rate = None if reasons else xirr(flows)
    if not reasons and rate is None:
        reasons.add("Недостаточно дат или нет однозначной ставки")
    return dict(start=opened.astimezone(MSK).date().isoformat(), end=day.isoformat(),
                deposits=deposits / 100, withdrawals=withdrawals / 100, cash=cash / 100,
                value=None if nav is None else nav / 100, gap=gap / 100, count=len(ops),
                amortization={k: v / 100 for k, v in sorted(amort.items())},
                xirr=rate, reasons=sorted(reasons))


async def load_report(svc, account):
    accounts = await svc._post(_ACCOUNTS_URL, {})
    svc._check_response(accounts)
    row, = [r for r in accounts.json()["accounts"] if r["id"] == account]
    opened = _instant(row["openedDate"])
    now = datetime.now(timezone.utc)
    ops = await svc.get_operations(account, opened.isoformat(), now.isoformat())
    response = await svc._post(_PORTFOLIO_URL, {"accountId": account})
    svc._check_response(response)
    snap = response.json()
    if snap.get("accountId") != account or not snap.get("positions"):
        raise ValueError("Invalid snapshot")
    return report(ops, snap, opened, now)
