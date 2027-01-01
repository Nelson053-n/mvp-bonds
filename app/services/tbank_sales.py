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


def verify_report(rows, report, *, split=None, short=False):
    """Match executions from one account. Retain only the matched evidence."""
    by_id = defaultdict(list)
    by_order = defaultdict(list)
    for r in report:
        by_id[r.get("tradeId")].append(r)
        by_order[r.get("orderId")].append(r)
    matched = {}
    used = set()
    for op in rows:
        kind = op["operation_type"].removeprefix("OPERATION_TYPE_")
        if kind not in TRADE:
            continue
        fills = op.get("tradesInfo", {}).get("trades", [])
        currency = op["cash_flow"]["currency"].lower()
        direction = "Покупка" if kind in BUY else "Продажа"
        total = fee = quantity = 0
        for fill in fills:
            number = fill.get("num")
            # Some placements change execution numbers between the two APIs.
            # Only an unambiguous execution of the same order may substitute.
            pool = by_id[number] or by_order[op["id"]]
            candidates = [r for r in pool if
                          r.get("figi") == op["figi"] and r.get("direction") == direction
                          and int(r["quantity"]) == int(fill["quantity"])
                          and abs((_time(fill) - _time({"date": r["tradeDatetime"]})).total_seconds()) < 2]
            if (not number or number in matched or not candidates
                    or any(r != candidates[0] for r in candidates)):
                raise ValueError("Исполнение")
            row = candidates[0]
            if not row.get("tradeId") or row["tradeId"] in used:
                raise ValueError("Исполнение")
            used.add(row["tradeId"])
            if not row.get("brokerCommission") or not row.get("totalOrderAmount"):
                raise ValueError("Комиссия")
            raw = row["brokerCommission"]
            # Some historical zero commissions have an explicit zero but no unit.
            if raw.get("currency") == "" and str(raw.get("units")) == "0" and raw.get("nano") == 0:
                raw = dict(raw, currency=currency)
            commission = _amount(raw, currency)
            if commission < 0:
                raise ValueError("Комиссия")
            matched[number] = dict(row, brokerCommission=raw, execution=number)
            fee += commission
            total += _amount(row["totalOrderAmount"], currency)
            quantity += int(row["quantity"])
        if (not fills or quantity != int(op["quantityDone"])
                or total != abs(_amount(op["cash_flow"], currency))):
            raise ValueError("Объём")
        if op.get("commission") and _amount(op["commission"], currency) != -fee:
            raise ValueError("Комиссия")
    if not matched:
        raise ValueError("Исполнение")
    return dict(fills=list(matched.values()), split=split, short=short)


def _reported(rows, proof, currency):
    # New orders without a report still follow the ordinary commission checks.
    fills = {r.get("execution", r["tradeId"]): r for r in proof["fills"]}
    covered = [o for o in rows if o["operation_type"].removeprefix("OPERATION_TYPE_") in TRADE
               and any(f.get("num") in fills for f in o.get("tradesInfo", {}).get("trades", []))]
    if len(fills) != len(proof["fills"]) or len(verify_report(covered, proof["fills"])["fills"]) != len(fills):
        raise ValueError("Исполнение")
    fees = {o["id"]: -sum(_amount(fills[f["num"]]["brokerCommission"], currency)
                           for f in o["tradesInfo"]["trades"]) for o in covered}
    return fees


def _calculate(rows, balance, currency, proof=None):
    reported = _reported(rows, proof, currency) if proof else {}
    fees = {}
    events = []
    for op in rows:
        kind = op["operation_type"].removeprefix("OPERATION_TYPE_")
        if kind in IGNORE:
            continue
        amount = _amount(op["cash_flow"], currency)
        if kind == "BROKER_FEE":
            key = op["parentOperationId"]
            if key in reported and amount == reported[key]:
                continue
            if not key or key in fees or amount > 0 or key in reported:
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

    if proof and proof.get("split"):
        day, ratio = proof["split"]
        if not isinstance(ratio, int) or ratio < 2:
            raise ValueError("Объём")
        events.append((_time({"date": day + "T00:00:00Z"}), "SPLIT", ratio, 0, None))
    units = basis = cost = proceeds = charges = sales = 0
    short = 0
    warning = ""
    for when, kind, qty, amount, op in sorted(events, key=lambda x: x[0]):
        if kind == "SPLIT":
            if not units or short:
                raise ValueError("Остаток или комиссия")
            units *= qty
            continue
        if kind == "BOND_REPAYMENT":
            if not units or amount > basis:
                raise ValueError("Амортизация")
            basis -= amount
            continue
        embedded = _amount(op["commission"], currency) if op.get("commission") else None
        fee = fees.pop(op["id"], reported.get(op["id"], embedded))
        if fee is None:
            warning = "Комиссия не подтверждена"
            fee = 0
        if fee > 0 or (embedded is not None and embedded != fee):
            raise ValueError("Комиссия")
        if short:
            if kind not in BUY or qty != short or op["id"] not in reported:
                raise ValueError("Нет себестоимости")
            cost -= amount + fee
            short = 0
        elif kind in BUY:
            units += qty
            basis -= amount + fee
        else:
            if qty > units:
                if units or not proof or not proof.get("short") or op["id"] not in reported:
                    raise ValueError("Нет себестоимости")
                short = qty
                proceeds += amount
                charges -= fee
                sales += qty
                continue
            # Weighted cost includes accrued interest and purchase fees. Leave
            # rounding residuals on the open lot until the final sale.
            removed = int((Decimal(basis) * qty / units).quantize(Decimal(1), rounding=ROUND_HALF_UP))
            basis -= removed
            units -= qty
            cost += removed
            proceeds += amount
            charges -= fee
            sales += qty
    if short or fees or units != balance:
        raise ValueError("Остаток или комиссия")
    return dict(quantity=sales, remaining=units, cost=cost/100, proceeds=proceeds/100,
                fees=charges/100, profit=(proceeds-cost-charges)/100, warning=warning)


def sale_history(operations, positions, redeemed, *, pending=(), reports=None):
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
            proof = (reports or {}).get(last.get("assetUid"))
            item.update(_calculate(rows, balance, currency, proof))
            if proof and not item["warning"]:
                item["verified"] = len(proof["fills"]) == sum(
                    len(o.get("tradesInfo", {}).get("trades") or [None]) for o in rows
                    if o["operation_type"].removeprefix("OPERATION_TYPE_") in TRADE
                )
        except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
            reason = str(exc)
            if reason not in {"Комиссия", "Разные валюты", "Движение бумаг", "Амортизация",
                              "Нет себестоимости", "Остаток или комиссия", "Исполнение", "Объём"}:
                reason = "История сделок"
            item.update(warning="Проверить · " + reason, profit=None)
        result.append(item)
    return sorted(result, key=lambda r: r["date"], reverse=True)
