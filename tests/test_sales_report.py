import pytest

from app.services.tbank_sales import sale_history, verify_report


def money(value):
    return {"currency": "rub", "units": str(value)}


def example(kind, day, qty, amount, fee):
    when = f"2023-01-{day:02d}T07:30:00Z"
    trade = dict(operation_type="OPERATION_TYPE_" + kind, id=str(day), date=when, quantity=qty,
                 quantityDone=qty, quantityRest=0, assetUid="U", figi="F", ticker="A", instrumentType="share",
                 tradesInfo={"trades": [dict(num=str(day), date=when, quantity=qty)]}, cash_flow=money(amount))
    report = dict(tradeId=str(day), tradeDatetime=when, quantity=qty, figi="F", ticker="A",
                  direction="Покупка" if kind == "BUY" else "Продажа",
                  totalOrderAmount=money(abs(amount)), brokerCommission=money(fee))
    return trade, report


def test_reported_sales():
    buy, b = example("BUY", 1, 5, -100, 0)
    sell, s = example("SELL", 2, 5, 130, 2)
    b["brokerCommission"] = dict(currency="", units="0", nano=0)
    b.update(tradeId="placement", orderId=buy["id"])
    rows = [sell, buy]
    proof = verify_report(rows, [b, s, dict(s)])
    assert sale_history(rows, [], set())[0]["warning"]
    item, = sale_history(rows, [], set(), reports={"U": proof})
    assert item["profit"] == 28 and not item["warning"] and item["verified"]
    assert sale_history(rows, [], {"A"}, reports={"other": proof})[0]["warning"]
    assert not sale_history(rows, [], set(), pending={"A"}, reports={"U": proof})
    sell["cash_flow"] = money(140)
    assert sale_history(rows, [], set(), reports={"U": proof})[0]["warning"]


@pytest.mark.parametrize('field,value', [('tradeId','99'),('figi','wrong'),('quantity',2),
    ('tradeDatetime','2020-01-01T00:00:00Z'),('direction','Продажа'),('totalOrderAmount',money(99)),
    ('brokerCommission',dict(currency='',units='1',nano=0)), ('brokerCommission',None),('brokerCommission',dict(currency='usd',units='1'))])
def test_bad_report(field, value):
    buy, b = example("BUY", 1, 5, -100, 0)
    with pytest.raises(ValueError):
        verify_report([buy], [dict(b, **{field:value})])


def test_split_short_and_duplicate_fee():
    buy, b = example("BUY", 1, 2, -100, 1)
    sell, s = example("SELL", 3, 10, 130, 2)
    fee = dict(buy, operation_type="OPERATION_TYPE_BROKER_FEE", cash_flow=money(-1), parentOperationId="1")
    rows = [buy, sell, dict(fee, id="4"), dict(fee, id="5")]
    proof = verify_report(rows, [b, s], split=("2023-01-02", 5))
    item, = sale_history(rows, [], set(), reports={"U": proof})
    assert item["quantity"] == 10 and item["profit"] == 27 and not item["warning"]
    cover, c = example("BUY", 4, 10, -110, 1)
    proof = verify_report([cover,sell], [c,s], short=True)
    item, = sale_history([cover,sell], [], set(), reports={"U": proof})
    assert item["profit"] == 17 and not item["warning"]
    assert sale_history([cover,sell], [], set())[0]["warning"]


def test_new_sale_is_not_covered_by_old_report():
    buy, b = example("BUY", 1, 5, -100, 0)
    sell, s = example("SELL", 2, 5, 130, 2)
    proof = verify_report([buy, sell], [b, s])
    later_buy, _ = example("BUY", 3, 1, -10, 0)
    later_sell, _ = example("SELL", 4, 1, 13, 1)
    rows = [buy, sell, later_buy, later_sell]
    item, = sale_history(rows, [], set(), reports={"U": proof})
    assert item["warning"] and not item.get("verified")
    later_buy["commission"] = money(0)
    later_sell["commission"] = money(-1)
    item, = sale_history(rows, [], set(), reports={"U": proof})
    assert not item["warning"] and not item["verified"] and item["profit"] == 30


def test_ambiguous_report_order():
    buy, b = example("BUY", 1, 5, -100, 0)
    b.update(tradeId="first", orderId=buy["id"])
    with pytest.raises(ValueError):
        verify_report([buy], [b, dict(b, tradeId="second")])


def test_report_multiple_short_sales_one_cover():
    first, f = example("SELL", 1, 10, 100, 1)
    second, s = example("SELL", 2, 10, 110, 1)
    third, t = example("SELL", 3, 20, 220, 2)
    cover, c = example("BUY", 4, 40, -400, 2)
    rows = [cover, second, first, third]
    proof = verify_report(rows, [f, s, t, c], short=True)
    item, = sale_history(rows, [], set(), reports={"U": proof})
    assert item["profit"] == 24 and item["verified"] and item["remaining"] == 0
    proof = verify_report(rows[1:], [f, s, t], short=True)
    assert sale_history(rows[1:], [], set(), reports={"U": proof})[0]["warning"]
