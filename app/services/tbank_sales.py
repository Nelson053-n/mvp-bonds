"""Reconstruct realized cash flows for securities, independently of coupon receipts."""
from collections import defaultdict
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP

BUY = {"BUY", "BUY_CARD"}
SELL = {"SELL", "SELL_CARD"}
TRADE = BUY | SELL
IGNORE = {"COUPON", "DIVIDEND", "DIV_EXT", "BOND_TAX", "DIVIDEND_TAX", "TAX", "OVERNIGHT"}


def _amount(raw, currency):
    if raw["currency"].lower() != currency:
        raise ValueError("Разные валюты")
    nano = int(str(raw.get("nano", 0)))
    units = int(str(raw["units"]))
    if abs(nano) >= 10**9 or nano % 10**7 or units * nano < 0:
        raise ValueError("Точность суммы")
    return units * 100 + nano // 10**7


def _time(op):
    return datetime.fromisoformat(op["date"].replace("Z", "+00:00"))


def _calculate(rows, balance, currency):
    fees = {}
    events = []
    for op in rows:
        kind = op["operation_type"].removeprefix("OPERATION_TYPE_")
        if kind in IGNORE:
            continue
        amount = _amount(op["cash_flow"], currency)
        if kind == "BROKER_FEE":
            key = op["parentOperationId"]
            if not key or key in fees or amount > 0:
                raise ValueError("Комиссия")
            fees[key] = amount
            continue
        if kind == "BOND_REPAYMENT" and amount > 0:
            events.append((_time(op), kind, 0, amount, op))
            continue
        if kind not in TRADE:
            raise ValueError("Движение бумаг")
        qty = int(str(op["quantityDone"]))
        rest = int(str(op["quantityRest"]))
        if (qty <= 0 or rest < 0 or qty + rest != int(str(op["quantity"]))
                or not amount or (kind in BUY) != (amount < 0)):
            raise ValueError("Объём")
        fills = op.get("tradesInfo", {}).get("trades", [])
        if fills and (any(int(str(t["quantity"])) <= 0 for t in fills)
                      or sum(int(str(t["quantity"])) for t in fills) != qty):
            raise ValueError("Исполнение")
        events.append((max(map(_time, fills), default=_time(op)), kind, qty, amount, op))

    units = basis = cost = proceeds = charges = sales = 0
    warning = ""
    for when, kind, qty, amount, op in sorted(events, key=lambda x: x[0]):
        if kind == "BOND_REPAYMENT":
            if not units or amount > basis:
                raise ValueError("Амортизация")
            basis -= amount
            continue
        embedded = _amount(op["commission"], currency) if op.get("commission") else None
        fee = fees.pop(op["id"], embedded)
        if fee is None:
            warning = "Комиссия не подтверждена"
            fee = 0
        if fee > 0 or (embedded is not None and embedded != fee):
            raise ValueError("Комиссия")
        if kind in BUY:
            units += qty
            basis -= amount + fee
        else:
            if qty > units:
                raise ValueError("Нет себестоимости")
            # Weighted cost includes accrued interest and purchase fees. Leave
            # rounding residuals on the open lot until the final sale.
            removed = int((Decimal(basis) * qty / units).quantize(Decimal(1), rounding=ROUND_HALF_UP))
            basis -= removed
            units -= qty
            cost += removed
            proceeds += amount
            charges -= fee
            sales += qty
    if fees or units != balance:
        raise ValueError("Остаток или комиссия")
    return dict(quantity=sales, remaining=units, cost=cost/100, proceeds=proceeds/100,
                fees=charges/100, profit=(proceeds-cost-charges)/100, warning=warning)


def sale_history(operations, positions, redeemed, *, pending=()):
    groups = defaultdict(list)
    for op in operations:
        if op.get("instrumentType") in ("share", "bond", "etf"):
            groups[op.get("assetUid") or op.get("figi")].append(op)
    result = []
    for rows in groups.values():
        sales = [o for o in rows if o["operation_type"].removeprefix("OPERATION_TYPE_") in SELL]
        if not sales:
            continue
        last = max(sales, key=_time)
        ticker = last["ticker"]
        if ticker.upper() in pending:
            continue  # Unresolved groups must not block an independent sale.
        # A fee can share the asset UID without carrying a position identifier.
        refs = {o["figi"] for o in rows if o.get("figi")}
        if last["instrumentType"] == "bond" and ticker in redeemed:
            continue
        currency = (last.get("cash_flow") or {}).get("currency", "").lower()
        item = dict(ticker=ticker, name=last.get("name") or ticker, type=last["instrumentType"],
                    date=last["date"], currency=currency, count=len(sales))
        try:
            balance = sum(Decimal(p["quantity"]["units"]) + Decimal(p["quantity"].get("nano", 0))/10**9
                          for p in positions if p.get("figi") in refs)
            item.update(_calculate(rows, balance, currency))
        except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
            reason = str(exc)
            if reason not in {"Комиссия", "Разные валюты", "Движение бумаг", "Амортизация",
                              "Нет себестоимости", "Остаток или комиссия", "Исполнение", "Объём"}:
                reason = "История сделок"
            item.update(warning="Проверить · " + reason, profit=None)
        result.append(item)
    return sorted(result, key=lambda r: r["date"], reverse=True)
