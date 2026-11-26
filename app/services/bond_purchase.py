"""Purchase at a user-specified clean price and settlement date, in the coupon currency."""
import math
from datetime import date
from decimal import Decimal, ROUND_HALF_UP


def money(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _yield_to_maturity(issue, schedule, settle, face, dirty):
    end = issue.get("maturity")
    offers = schedule["offers"]
    if (not end or not schedule["complete"] or any(not d or d >= settle for d in offers)
            or (issue.get("offer_date") or "") >= settle):
        return None
    coupons = sorted((c for c in schedule["coupons"] if (c["date"] or "") > settle), key=lambda c: c["date"])
    principal = [p for p in schedule["amortizations"] if (p["date"] or "") > settle]
    if not coupons or not principal or coupons[-1]["date"] != end or max(p["date"] for p in principal) != end:
        return None
    if any(c["startdate"] != prev["date"] for prev, c in zip(coupons, coupons[1:])):
        return None
    if any(p["value"] is None or p["value"] < 0 for p in coupons + principal):
        return None
    if abs(sum(Decimal(str(p["value"])) for p in principal) - face) > Decimal("0.01"):
        return None
    start = date.fromisoformat(settle)
    flows = [((date.fromisoformat(p["date"]) - start).days / 365, float(p["value"]))
             for p in coupons + principal if p["value"]]
    # Solve for log(1 + effective annual yield). This also admits negative yields.
    def pv(log_rate):
        return sum(amount * math.exp(min(700, -log_rate * years)) for years, amount in flows)

    lo, hi = -40.0, 40.0
    if not pv(lo) >= dirty >= pv(hi):
        return None
    for _ in range(80):
        mid = (lo + hi) / 2
        if pv(mid) > dirty:
            lo = mid
        else:
            hi = mid
    return str(money(Decimal(str(100 * math.expm1((lo + hi) / 2)))))


def calculate_purchase(issue: dict, schedule: dict, settlement: date, clean_price_pct: Decimal,
                       quantity: int) -> dict:
    settle = settlement.isoformat()
    periods = [c for c in schedule["coupons"]
               if c.get("startdate") and c.get("date") and c["startdate"] <= settle < c["date"]]
    if len(periods) != 1 or (issue.get("maturity") and settle >= issue["maturity"]):
        raise ValueError("Для выбранной даты нет однозначного действующего купонного периода.")
    coupon = periods[0]
    currency = coupon.get("faceunit")
    if currency == "SUR":
        currency = "RUB"
    if currency not in {"RUB", "EUR", "USD", "CNY", "CHF", "GBP", "HKD"}:
        raise ValueError("Для валюты купона расчёт с точностью до сотых недоступен.")
    if coupon["facevalue"] is None or coupon["facevalue"] <= 0 or coupon["value"] is None:
        raise ValueError("Биржа ещё не опубликовала номинал или сумму купона для этой даты.")
    start, finish = date.fromisoformat(coupon["startdate"]), date.fromisoformat(coupon["date"])
    period_days, days = (finish - start).days, (settlement - start).days
    face, amount = Decimal(str(coupon["facevalue"])), Decimal(str(coupon["value"]))
    if any(start.isoformat() < (p["date"] or "") <= settle for p in schedule["amortizations"]):
        raise ValueError("Внутри купонного периода изменился номинал. Требуется методика выпуска.")
    accrued = money(amount * days / period_days)
    clean = face * clean_price_pct / 100
    total = money(clean * quantity) + accrued * quantity
    ytm = _yield_to_maturity(issue, schedule, settle, face, float(clean + accrued))
    return {
        "secid": issue["ticker"], "isin": issue.get("isin"), "name": issue["name"],
        "settlement": settle, "quantity": quantity, "clean_price_pct": str(clean_price_pct),
        "currency": currency, "face_value": str(face), "coupon_amount": str(amount),
        "period_start": start.isoformat(), "period_end": finish.isoformat(),
        "days_elapsed": days, "period_days": period_days,
        "clean_per_bond": str(money(clean)), "accrued_per_bond": str(accrued),
        "clean_total": str(money(clean * quantity)), "accrued_total": str(accrued * quantity),
        "purchase_total": str(total), "ytm_pct": ytm,
        "method": "coupon_amount_actual_days_v1", "ytm_method": "effective_act_365_fixed_cashflows",
        "source": f"https://iss.moex.com/iss/securities/{issue['ticker']}/bondization.json",
        "page": f"/bond/{issue['ticker']}",
    }
