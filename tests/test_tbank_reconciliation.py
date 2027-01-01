"""The cabinet's T-Bank sync routes, with only broker I/O and credentials replaced."""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from app.api import tbank
from app.services import tbank_sync_service
from app.services.tbank_service import TBankService


def position(ticker):
    return {"ticker": ticker, "figi": "F-" + ticker, "instrumentType": "bond",
            "quantity": {"units": "10"}, "averagePositionPrice": {"units": "900"}}


def trade(kind, hours, qty=10, **fields):
    if kind == "COUPON" and "payment" in fields:
        fields["payment"].setdefault("currency", "rub")
    when = (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()
    return {
        "type": "OPERATION_TYPE_" + kind, "id": str(hours), "figi": "F-A",
        "brokerAccountId": "account", "ticker": "A",
        "instrumentType": "bond", "state": "OPERATION_STATE_EXECUTED",
        "date": when, "tradesInfo": {"trades": [{"date": when, "quantity": str(qty)}]},
        "quantity": str(qty), "quantityDone": str(qty), "quantityRest": "0",
        **fields,
    }


@pytest.fixture
def broker(monkeypatch, storage_service, client, auth_headers):
    db = storage_service
    with db._connect() as conn:
        conn.execute("DELETE FROM rate_limits WHERE key LIKE 'broker-sync%'")
    pid = db.create_portfolio(1, "Synthetic T-Bank")
    db.upsert_sync_config(pid, "fake", "test", "account", True)
    seen = (datetime.now(timezone.utc) - timedelta(hours=4)).isoformat()
    db.update_sync_status(pid, seen, None)
    db.update_operations_sync_at(pid, seen)
    buy = trade("BUY", -7)
    data = SimpleNamespace(
        pid=pid, db=db, seen=seen, journal_buy=buy,
        snapshot={"accountId": "account", "positions": [
            {"ticker": "RUB000UTSTOM", "instrumentType": "currency", "quantity": {"units": "12"}},
        ]},
        journal={"items": [trade("SELL", -2), buy, trade("COUPON", -5, payment={"units": "48"})],
                 "hasNext": False},
    )

    def hold(qty=10):
        db.add_item("A", "bond", qty, 900, pid, source="tbank", figi="F-A")
        db.upsert_tbank_coupons(pid, "F-A", 48, buy["date"])

    def coupons():
        with db._connect() as conn:
            return conn.execute(
                "SELECT coupons_total,first_buy_date,updated_at FROM tbank_coupons "
                "WHERE portfolio_id=? AND figi='F-A'", (pid,),
            ).fetchall()

    async def post(self, url, payload, **kwargs):
        if url.endswith("/GetAccounts"):
            return httpx.Response(200, json={"accounts": [{"id": "account"}, {"id": "other"}]})
        if url.endswith("/BondBy"):
            if hasattr(data, "bonds"):
                return httpx.Response(200, json={"instrument": data.bonds[payload["id"]]})
            assert payload["id"] == "F-A"
            return httpx.Response(200, json={"instrument": data.bond})
        assert payload["accountId"] == "account"
        if url.endswith("/GetPositions"):
            return httpx.Response(200, json=data.balances)
        if url.endswith("/GetPortfolio"):
            return httpx.Response(200, json=data.snapshot)
        assert payload["state"] == "OPERATION_STATE_EXECUTED"
        assert url.endswith("/GetOperationsByCursor")
        if data.journal is None:
            return httpx.Response(503)
        if "cursor" in payload:
            assert payload["cursor"] == "page-2"
            return httpx.Response(200, json=data.page2)
        return httpx.Response(200, json=data.journal)

    async def request(action="now", **fields):
        path = "/tbank/sync/" + action
        if action == "status":
            return await client.get(path, params={"portfolio_id": pid}, headers=auth_headers)
        return await client.post(path, json={"portfolio_id": pid, **fields}, headers=auth_headers)

    async def sync():
        response = await request()
        assert response.status_code == 200
        return response.json()

    data.hold, data.coupons, data.request, data.sync = hold, coupons, request, sync
    monkeypatch.setattr(tbank, "user_can_autosync", lambda _: True)
    monkeypatch.setattr(tbank_sync_service, "decrypt_and_maybe_migrate", lambda _: ("synthetic", None))
    monkeypatch.setattr(TBankService, "_post", post)
    yield data
    db.delete_portfolio(pid)


@pytest.mark.parametrize("case", [
    "partial", "rebuy", "old_sale", "fraction", "missing_buy", "partial_fill",
    "duplicate", "unknown", "same_time", "future", "wrong_account", "wrong_figi",
    "unfinished_page", "empty_snapshot", "unpriced", "inconsistent_total",
    "no_snapshot", "other_account", "same_ticker", "renamed", "no_checkpoint",
    "no_fills", "cancelled", "repeated_cursor", "unavailable", "no_timezone", "bad_order",
    "late_execution", "duplicate_position", "negative", "no_quantity", "old_window", "lost_coupon",
    "empty_tail", "missing_cash_qty", "conflicting_instrument", "duplicate_fill", "missing_transfer_id",
])
async def test_unproven_sale_keeps_position_and_exact_coupon_row(broker, case):
    b = broker
    b.hold(10.000000001 if case == "fraction" else 10)
    sell, buy, coupon = b.journal["items"]
    if case == "partial":
        b.journal["items"][0] = trade("SELL", -2, 4)
    elif case == "rebuy":
        b.journal["items"].insert(0, trade("BUY", -1, 2))
    elif case == "old_sale":
        b.journal["items"] = [trade("BUY", -5, id="rebuy"), buy, trade("SELL", -6), coupon]
    elif case == "missing_buy":
        b.journal["items"] = [sell, coupon]
    elif case == "partial_fill":
        sell.update(quantityDone="4", quantityRest="6")
    elif case == "duplicate":
        b.journal["items"].append(sell)
    elif case == "unknown":
        b.journal["items"].append(trade("INPUT_SECURITIES", -1))
    elif case == "same_time":
        first = trade("SELL", -2, 5)
        b.journal["items"] = [buy, first, dict(first, id="second"), coupon]
    elif case == "future":
        sell["tradesInfo"] = {"trades": [{"date": trade("SELL", 1)["date"], "quantity": "10"}]}
    elif case == "wrong_account":
        sell["brokerAccountId"] = "other"
    elif case == "wrong_figi":
        sell["figi"] = "F-B"
    elif case == "unfinished_page":
        b.journal["hasNext"] = True
    elif case == "empty_snapshot":
        b.snapshot["positions"] = []
    elif case == "unpriced":
        b.snapshot["positions"].append(dict(position("A"), averagePositionPrice=None))
    elif case == "inconsistent_total":
        b.snapshot["totalAmountBonds"] = {"units": "1000"}
    elif case == "no_snapshot":
        b.snapshot.pop("positions")
    elif case == "other_account":
        b.snapshot["accountId"] = "other"
    elif case == "same_ticker":
        b.snapshot["positions"].append(dict(position("A"), figi="F-B"))
    elif case == "renamed":
        b.snapshot["positions"].append(dict(position("B"), figi="F-A"))
    elif case == "no_checkpoint":
        b.db.update_sync_status(b.pid, None, None)
    elif case == "no_fills":
        sell.pop("tradesInfo")
    elif case == "cancelled":
        sell["state"] = "OPERATION_STATE_CANCELED"
    elif case == "repeated_cursor":
        b.journal.update(hasNext=True, nextCursor="page-2")
        b.page2 = {"items": [trade("BUY", -9)], "hasNext": True, "nextCursor": "page-2"}
    elif case == "unavailable":
        b.journal = None
    elif case == "no_timezone":
        sell["date"] = sell["date"].split("+")[0]
    elif case == "bad_order":
        sell["date"] = trade("SELL", -1)["date"]
    elif case == "late_execution":
        buy["tradesInfo"]["trades"][0]["date"] = trade("BUY", -1)["date"]
    elif case == "duplicate_position":
        b.snapshot["positions"] += [position("A"), position("A")]
    elif case == "negative":
        b.snapshot["positions"].append(dict(position("A"), quantity={"units": "-1"}))
    elif case == "no_quantity":
        sell.pop("quantity")
    elif case == "old_window":
        b.journal["items"][1] = trade("BUY", -6)
    elif case == "lost_coupon":
        b.journal["items"].remove(coupon)
    elif case == "empty_tail":
        b.journal.update(hasNext=True, nextCursor="page-2")
        b.page2 = {"items": [], "hasNext": False}
    elif case == "missing_cash_qty":
        b.snapshot["positions"][0].pop("quantity")
    elif case == "conflicting_instrument":
        b.journal["items"].append(trade("BUY", -1, figi="F-DIFFERENT"))
    elif case == "duplicate_fill":
        sell["tradesInfo"]["trades"] = [
            {"num": "42", "quantity": "5", "date": sell["date"]},
            {"num": "42", "quantity": "5", "date": trade("SELL", -1)["date"]},
        ]
    elif case == "missing_transfer_id":
        b.journal["items"].append(trade("INPUT_SECURITIES", -1, figi=""))
    before = b.db.get_tbank_items(b.pid), b.coupons()
    result = await b.sync()
    assert (b.db.get_tbank_items(b.pid), b.coupons()) == before
    status = (await b.request("status")).json()
    if case in {"empty_snapshot", "no_snapshot", "other_account", "inconsistent_total",
                "missing_cash_qty", "unpriced", "same_ticker", "renamed", "duplicate_position", "negative"}:
        assert not result["ok"] and status["last_sync_error"]
        assert not result["removed_candidates"] and not status["pending_removal"]
    else:
        assert "A" in result["removed_candidates"] and "A" in status["pending_removal"]


@pytest.mark.parametrize("missing_field", ["averagePositionPrice", "ticker", "instrumentType"])
async def test_raw_holding_after_rebuy_never_prompts_deletion(broker, missing_field):
    b = broker
    b.hold()
    raw = position("A")
    raw.pop(missing_field)
    b.snapshot["positions"].append(raw)
    b.journal["items"].insert(0, trade("BUY", -1))
    b.journal["items"].append(trade("COUPON", -3, payment={"units": "5"}))
    b.db.update_sync_status(b.pid, b.seen, "PENDING_REMOVAL:A")
    before = b.db.get_tbank_items(b.pid), b.coupons()
    assert raw["figi"] == "F-A" and int(raw["quantity"]["units"]) > 0
    assert TBankService._positions_to_items([raw]) == []
    result = await b.sync()
    assert not result["removed_candidates"] and result["removed"] == 0
    assert not result["ok"] and result["errors"] and result["sync_error"]
    status = (await b.request("status")).json()
    assert status["last_sync_error"] and not status["pending_removal"]
    assert (await b.request("confirm-removal", tickers=["A"], confirm=True)).status_code == 409
    assert (b.db.get_tbank_items(b.pid), b.coupons()) == before
    assert b.db.get_sync_config(b.pid)["last_operations_sync_at"] == b.seen


async def test_full_close_is_soft_scoped_and_replay_safe(broker):
    b = broker
    b.hold()
    b.db.add_item("A", "bond", 3, 800, b.pid)
    b.db.add_item("S", "stock", 1, 10, b.pid, source="tbank", figi="F-S")
    before = b.coupons()
    b.journal = {"items": [trade("SELL", -1, 4)], "hasNext": True, "nextCursor": "page-2"}
    b.page2 = {"items": [trade("SELL", -2, 6), trade("COUPON", -5, payment={"units": "48"}),
                         b.journal_buy], "hasNext": False}
    result = await b.sync()
    assert [i["ticker"] for i in b.db.get_tbank_items(b.pid)] == ["S"]
    assert b.coupons() == before
    assert result["removed"] == 1 and not result["removed_candidates"] and result["ok"]
    assert (await b.sync())["removed"] == 0
    assert b.coupons() == before
    with b.db._connect() as conn:
        rows = conn.execute("SELECT source,deleted_at IS NULL FROM portfolio_items "
                            "WHERE portfolio_id=? AND ticker='A' ORDER BY id", (b.pid,)).fetchall()
    assert rows == [("tbank", 0), ("manual", 1)]


@pytest.mark.parametrize("action", ["now", "enable"])
async def test_partial_write_keeps_two_rows_and_the_error_until_retry(broker, monkeypatch, action):
    b = broker
    b.snapshot["positions"] += [position(t) for t in "BCD"]
    b.journal["items"] = []
    original = b.db.add_item

    def fail_one(**kwargs):
        if kwargs["ticker"] == "C":
            raise RuntimeError("synthetic write failure")
        return original(**kwargs)

    monkeypatch.setattr(b.db, "add_item", fail_one)
    extra = dict(account_id="account", token="test-only-placeholder", bonds_only=True) if action == "enable" else {}
    result = (await b.request(action, **extra)).json()
    assert [i["ticker"] for i in b.db.get_tbank_items(b.pid)] == ["B", "D"]
    assert result["added"] == 2 and not result["ok"]
    assert result["errors"] == ["C"] and "C" in result["sync_error"]
    assert (await b.request("status")).json()["last_sync_error"] == result["sync_error"]
    monkeypatch.setattr(b.db, "add_item", original)
    retry = await b.sync()
    assert retry["ok"] and retry["added"] == 1 and not retry["errors"]
    assert (await b.request("status")).json()["last_sync_error"] is None
    assert len(b.db.get_tbank_items(b.pid)) == 3


async def test_close_failure_rolls_back_whole_batch_and_reports_error(broker):
    b = broker
    b.hold()
    b.db.add_item("B", "bond", 10, 800, b.pid, source="tbank", figi="F-B")
    b.journal["items"] += [trade("BUY", -8, figi="F-B", ticker="B"),
                           trade("SELL", -1, figi="F-B", ticker="B")]
    before = b.db.get_tbank_items(b.pid), b.coupons()
    with b.db._connect() as conn:
        conn.execute(f"""CREATE TRIGGER fail_second_{b.pid} BEFORE UPDATE OF deleted_at ON portfolio_items
                         WHEN OLD.portfolio_id={b.pid} AND OLD.ticker='B'
                         BEGIN SELECT RAISE(ABORT, 'synthetic fault'); END""")
    result = await b.sync()
    assert not result["ok"] and result["removed"] == 0 and result["errors"] == ["A", "B"]
    assert (b.db.get_tbank_items(b.pid), b.coupons()) == before
    status = (await b.request("status")).json()
    assert status["pending_removal"] == ["A", "B"] and status["last_sync_error"]
    assert (await b.request("confirm-removal", tickers=["B"], confirm=False)).is_success
    status2 = (await b.request("status")).json()
    assert status2["pending_removal"] == ["A"]
    assert status2["last_sync_error"] == status["last_sync_error"] == result["sync_error"]


async def test_manual_confirmation_is_scoped_to_pending_broker_rows(broker):
    b = broker
    b.hold()
    b.db.add_item("A", "bond", 2, 99, b.pid)
    b.journal["items"] = []
    before = b.coupons()
    assert (await b.sync())["removed_candidates"] == ["A"]
    assert (await b.request("confirm-removal", tickers=["A", "B"], confirm=True)).status_code == 409
    assert (await b.request("confirm-removal", tickers=["A"], confirm=True)).json()["removed"] == 1
    assert (await b.request("confirm-removal", tickers=["A"], confirm=True)).status_code == 409
    assert [i["source"] for i in b.db.get_items(b.pid)] == ["manual"]
    assert b.coupons() == before


async def test_reappeared_position_rejects_stale_confirmation_and_gets_new_coupon(broker):
    b = broker
    b.hold()
    before = b.coupons()
    b.journal["items"] = [b.journal_buy]
    assert (await b.sync())["removed_candidates"] == ["A"]
    assert b.coupons() == before
    b.snapshot["positions"].append(position("A"))
    b.journal["items"].append(trade("COUPON", -1, payment={"units": "58"}))
    assert (await b.sync())["ok"]
    assert (await b.request("confirm-removal", tickers=["A"], confirm=True)).status_code == 409
    assert b.db.get_tbank_items(b.pid)[0]["quantity"] == 10
    assert b.coupons()[0][0] == 58
    after = b.coupons()
    assert (await b.sync())["ok"] and b.coupons() == after


@pytest.mark.parametrize(("account", "status"), [("unknown", 400), ("other", 409)])
async def test_sync_cannot_switch_accounts(broker, account, status):
    b = broker
    b.hold()
    before = b.db.get_tbank_items(b.pid), b.coupons()
    response = await b.request("enable", token="test-only-placeholder", account_id=account, bonds_only=True)
    assert response.status_code == status
    assert b.db.get_sync_config(b.pid)["tbank_account_id"] == "account"
    assert (b.db.get_tbank_items(b.pid), b.coupons()) == before


async def test_incomplete_journal_never_replaces_active_coupons(broker):
    b = broker
    b.hold()
    before = b.coupons()
    b.snapshot["positions"].append(position("A"))
    b.journal["items"] = [b.journal_buy, trade("COUPON", -1, payment={"units": "9"})]
    result = await b.sync()
    assert not result["ok"] and b.coupons() == before
    assert b.db.get_sync_config(b.pid)["last_operations_sync_at"] == b.seen
    b.journal.update(hasNext=True)
    b.journal["items"][-1]["payment"]["units"] = "60"
    assert not (await b.sync())["ok"] and b.coupons() == before


async def test_history_page_limit_preserves_positions(broker, monkeypatch):
    from app.services import tbank_service
    monkeypatch.setattr(tbank_service, "_HISTORY_PAGES", 1)
    broker.hold()
    before = broker.coupons()
    broker.journal.update(hasNext=True, nextCursor="page-2")
    broker.page2 = {"items": [trade("BUY", -10)], "hasNext": False}
    result = await broker.request()
    assert result.status_code == 400 and "лимит" in result.json()["detail"]
    assert broker.coupons() == before
    assert broker.db.get_tbank_items(broker.pid)[0]["ticker"] == "A"


async def test_broker_owner_and_request_caps(broker):
    tbank_sync_service._active_owners.add(1)
    try:
        for _ in range(6):
            assert (await broker.sync())["skipped"]
        assert (await broker.request()).status_code == 429
    finally:
        tbank_sync_service._active_owners.discard(1)


def redeemed(b):
    def rub(amount):
        return dict(currency="rub", units=str(amount))
    b.hold()
    b.db.update_sync_status(b.pid, b.seen, "PENDING_REMOVAL:A")
    b.bond = dict(figi="F-A", isin="A", initialNominal=rub(1000), nominal=rub(0))
    b.balances = {"securities": [], "limitsLoadingInProgress": False}
    b.journal_buy.update(payment=rub(-9100), commission=rub(-4))
    b.journal["items"] = [
        trade("BOND_REPAYMENT_FULL", -1, 0, payment=rub(2000)),
        trade("COUPON", -0.5, 0, payment=rub(12)),
        trade("BOND_REPAYMENT", -3, 0, payment=rub(8000)),
        trade("BROKER_FEE", -6, 0, payment=rub(-4), parentOperationId=b.journal_buy["id"]),
        b.journal["items"][2], b.journal_buy,
    ]


async def test_redemption_pending_coupons_cash_and_profit(broker, client, auth_headers):
    b = broker
    redeemed(b)
    prior = b.coupons()
    result = await b.sync()
    assert result["ok"] and result["removed"] == 1 and not result["removed_candidates"]
    assert not b.db.get_tbank_items(b.pid) and prior == b.coupons()
    assert (await b.sync())["removed"] == 0
    for _ in range(2):
        r = await client.get(f"/portfolios/{b.pid}/table", headers=auth_headers)
        assert r.status_code == 200
        assert r.json()["closed_coupons"] == 60 and r.json()["redemption_profit"] == 896
    assert b.db.get_sync_config(b.pid)["cash_balance"]
    assert not b.db.get_sync_config(b.pid)["last_sync_error"]


@pytest.mark.parametrize("case", ["partial", "rebuy", "duplicate", "missing", "present", "blocked",
                                  "account", "currency", "qty", "fee", "snapshot", "rollback", "fraction", "nonzero", "in_progress"])
async def test_redemption_ambiguous_keeps_position(broker, case):
    b = broker
    redeemed(b)
    ops = b.journal["items"]
    if case == "partial":
        ops[0]["type"] = "OPERATION_TYPE_BOND_REPAYMENT"
    elif case == "rebuy":
        ops.append(trade("BUY", -0.1, payment=dict(currency="rub", units="-1")))
    elif case == "duplicate":
        ops.append(dict(ops[0], id="other"))
    elif case == "missing":
        ops.pop(2)
    elif case == "present":
        b.snapshot["positions"].append(position("A"))
    elif case == "blocked":
        b.balances["securities"].append(dict(figi="F-A", balance="0", blocked="10"))
    elif case == "account":
        ops[0]["brokerAccountId"] = "other"
    elif case == "currency":
        ops[0]["payment"]["currency"] = "usd"
    elif case == "qty":
        ops[-1]["quantityDone"] = "9"
    elif case == "fee":
        ops[3]["payment"]["units"] = "-5"
    elif case == "snapshot":
        b.snapshot["positions"] = []
    elif case == "fraction":
        ops[-1]["quantityDone"] = 10.5
    elif case == "nonzero":
        b.bond["nominal"]["units"] = "100"
    elif case == "in_progress":
        b.balances["limitsLoadingInProgress"] = True
    else:
        with b.db._connect() as conn:
            conn.execute("""CREATE TRIGGER fail_redeem BEFORE INSERT ON tbank_redemptions
                            BEGIN SELECT RAISE(ABORT,'test'); END""")
    try:
        result = await b.sync()
        assert result["removed"] == 0 and b.db.get_tbank_items(b.pid)
        assert b.db.redemption_profit(b.pid) == 0
        if case == "rollback":
            assert not result["ok"]
    finally:
        if case == "rollback":
            with b.db._connect() as conn:
                conn.execute("DROP TRIGGER fail_redeem")


async def test_redemption_two_buys_amortization_and_late_coupon(broker, client, auth_headers, monkeypatch):
    b = broker
    b.hold(200)
    b.bond = dict(figi="F-A", isin="A", initialNominal=dict(units="1000", currency="rub"),
                  nominal=dict(units="0", currency="rub"))
    b.balances = {"securities": [], "limitsLoadingInProgress": False}

    def flow(kind, h, minor, qty=0, **extra):
        units = int(minor / 100)
        money = dict(currency="rub", units=str(units), nano=(minor - units * 100) * 10**7)
        return trade(kind, h, qty, payment=money, **extra)

    purchases = [flow("BUY", -48, -9667000, 100), flow("BUY", -47, -9670710, 100)]
    fees = [flow("BROKER_FEE", -46+i, -3867, parentOperationId=p["id"]) for i, p in enumerate(purchases)]
    for p, fee in zip(purchases, fees):
        p["commission"] = fee["payment"]
    payouts = [flow("BOND_REPAYMENT", -18+i, 1660000 if i < 8 else 1680000) for i in range(11)]
    payouts.append(flow("BOND_REPAYMENT_FULL", -6, 1680000))
    coupons = [flow("COUPON", -40+i, 190000) for i in range(14)]
    b.journal["items"] = payouts + fees + coupons + purchases
    b.db.update_sync_status(b.pid, b.seen, "PENDING_REMOVAL:A")
    assert (await b.sync())["removed"] == 1
    assert b.db.redemption_profit(b.pid) == 6545.56
    b.journal["items"].append(flow("COUPON", -1, 155400))
    assert (await b.sync())["removed"] == 0
    monkeypatch.setattr(b.db, "get_portfolios", lambda _: [{"id": b.pid, "name": "isolated"}])
    for path in [f"{b.pid}/table", "all/table?group=ticker"]:
        data = (await client.get("/portfolios/" + path, headers=auth_headers)).json()
        assert data["closed_coupons"] == 28154 and data["redemption_profit"] == 6545.56
    with b.db._connect() as conn:
        assert conn.execute("SELECT count(*) FROM tbank_coupon_events WHERE portfolio_id=?", (b.pid,)).fetchone()[0] == 15


@pytest.mark.parametrize('scenario', ['partial_buy', 'partial_sale', 'bad_rest', 'sale', 'split', 'amort', 'ofz', 'foreign', 'excess', 'held', 'transfer'])
async def test_historical_redemption(broker, client, auth_headers, scenario):
    b = broker
    def rub(units):
        return dict(units=str(units), currency='rub')
    def order(kind, hours, amount, qty=0, **kw):
        return trade(kind, hours, qty, payment=rub(amount), **kw)
    bond = dict(figi='F-A', isin='A', ticker='A', nominal=rub(0), initialNominal=rub(1000), name='Test')
    b.bonds = {'F-A': bond}
    b.balances = dict(securities=[], limitsLoadingInProgress=False)
    ops = [order('BUY', -9, -9900, 10, commission=rub(-5)), order('COUPON', -4, 70),
           order('BOND_REPAYMENT_FULL', -1, 10000)]
    expected = 95
    if scenario in ('partial_buy', 'bad_rest'):
        ops[0].update(quantity='25', quantityRest='15' if scenario == 'partial_buy' else '14')
    if scenario in ('sale', 'foreign', 'partial_sale'):
        b.bonds['F-B'] = dict(bond, figi='F-B', isin='B' if scenario == 'foreign' else 'A')
        ops[0]['figi'] = 'F-B'
        ops.append(order('SELL', -3, 2050, 2, commission=rub(-2)))
        ops[2]['payment'] = rub(8000)
        if scenario == 'partial_sale':
            ops[-1].update(quantity='8', quantityRest='6')
        expected = 143
    if scenario == 'ofz':
        bond['isin'] = 'RU000A100EG3'
    if scenario == 'held':
        b.snapshot['positions'].append(position('A'))
    if scenario == 'transfer':
        ops.append(order('INPUT_SECURITIES', -5, 0, 1))
    if scenario in ('split', 'excess'):
        ops.append(order('BOND_REPAYMENT_FULL', -2, 2500))
        if scenario == 'split':
            ops[2]['payment'] = rub(7500)
    if scenario == 'amort':
        ops.extend([order('BOND_REPAYMENT', -7, 2000),
                    order('BUY', -6, -795, 1, commission=rub(-1))])
        ops[2]['payment'] = rub(8800)
        expected = 99
    b.journal['items'] = ops[::-1]
    b.db.update_operations_sync_at(b.pid, None)
    for _ in range(2):
        assert (await b.sync())['ok']
    url = f'/tbank/sync/redemptions?portfolio_id={b.pid}'
    assert (await client.get(url)).status_code in (401, 403)
    r = await client.get(url, headers=auth_headers)
    assert r.status_code == 200
    if scenario in ('bad_rest', 'held', 'foreign', 'excess', 'transfer'):
        assert r.json()['items'] == [] and b.db.redemption_profit(b.pid) == 0
        return
    row, = r.json()['items']
    assert row['name'] == 'Test' and row['isin'] == bond['isin']
    assert row['profit'] == expected + 70 and row['coupons'] == 70
    assert b.db.redemption_profit(b.pid) == expected
    assert b.db.closed_coupon_total(b.pid) == 70
    assert not b.db.get_tbank_items(b.pid)


async def test_redemption_history_uses_current_account_only(broker, client, auth_headers):
    b = broker
    redeemed(b)
    assert (await b.sync())["removed"] == 1
    b.db.upsert_sync_config(b.pid, "fake", "test", "other", True)
    assert b.db.redemption_history(b.pid) == [] and b.db.redemption_profit(b.pid) == 0
    b.db.upsert_sync_config(b.pid, "fake", "test", "account", True)
    assert b.db.redemption_history(b.pid)[0]["profit"] == 956
    from app.services.auth_service import auth_service
    user = auth_service.register("redemption_other", "synthetic")
    response = await client.get(f"/tbank/sync/redemptions?portfolio_id={b.pid}",
                                headers={"Authorization": "Bearer " + user["access_token"]})
    assert response.status_code in (403, 404)


async def test_backfill_on_new_connection(broker):
    b = broker
    b.db.update_operations_sync_at(b.pid, None)
    b.bond = dict(figi="F-A", isin="A", initialNominal=dict(units="1000", currency="rub"),
                  nominal=dict(units="0", currency="rub"))
    b.balances = dict(securities=[], limitsLoadingInProgress=False)
    b.journal_buy.update(payment=dict(currency="rub", units="-9000"), commission=dict(currency="rub", units="-2"))
    b.journal["items"][0] = trade("BOND_REPAYMENT_FULL", -1, 0, payment=dict(currency="rub", units="10000"))
    r = await b.request("enable", account_id="account", token="test-only-placeholder", bonds_only=True)
    assert r.status_code == 200 and r.json()["ok"]
    assert b.db.redemption_profit(b.pid) == 998 and b.db.closed_coupon_total(b.pid) == 48


@pytest.mark.parametrize("case", ["closed", "partial", "rebuy", "amort", "fee", "usd", "missing"])
async def test_sales_replay(broker, client, auth_headers, case):
    b = broker
    def cash(value):
        return dict(currency="usd" if case == "usd" else "rub", units=str(value))
    def order(kind, hours, qty, amount):
        return trade(kind, hours, qty, assetUid="uid", payment=cash(amount), commission=cash(-1))
    buy = order("BUY", -9, 10, -9000)
    sale = order("SELL", -3, 10, 9900)
    ops = [buy, sale]
    profit = 898
    if case == "partial":
        buy.update(quantity="20", quantityDone="20", payment=cash(-18000))
        buy['tradesInfo']['trades'][0]['quantity'] = '20'
        profit = 898.5
    if case in ("partial", "rebuy"):
        b.snapshot['positions'].append(position("A"))
    if case == "rebuy":
        ops.append(order("BUY", -1, 10, -9000))
    if case == "amort":
        ops.append(trade("BOND_REPAYMENT", -5, 0, assetUid="uid", payment=cash(100)))
        profit += 100
    if case == "fee":
        ops.append(trade("BROKER_FEE", -2, 0, assetUid="uid", parentOperationId=sale["id"], payment=cash(-1)))
    if case == "missing":
        del buy["commission"]
    b.journal["items"] = ops[::-1]
    for _ in range(2):
        assert (await b.sync())["ok"]
    url = f"/tbank/sync/sales?portfolio_id={b.pid}"
    assert (await client.get(url)).status_code in (401, 403)
    result = await client.get(url, headers=auth_headers)
    assert result.status_code == 200
    row, = result.json()["items"]
    assert row["profit"] == profit + (case == "missing")
    assert bool(row["warning"]) == (case == "missing")
    assert row["provisional"] == (case == "missing")
    assert b.db.sales_profit(b.pid) == (0 if case in ("usd", "missing") else profit)
    assert (await client.get(f"/portfolios/{b.pid}/table", headers=auth_headers)).json()["sales_profit"] == b.db.sales_profit(b.pid)


async def test_sales_scope_replay_and_truncated_history(broker, client, auth_headers):
    b = broker
    b.journal['items'] = [
        trade('SELL', -2, payment=dict(units='105', currency='rub'), commission=dict(units='-1', currency='rub')),
        trade('BUY', -4, payment=dict(units='-90', currency='rub'), commission=dict(units='-1', currency='rub')),
    ]
    assert (await b.sync())['ok']
    assert b.db.sales_profit(b.pid) == 13
    b.journal['items'].pop()
    assert not (await b.sync())['ok']
    assert b.db.sales_profit(b.pid) == 13
    b.db.upsert_sync_config(b.pid, 'fake', 'test', 'other', True)
    assert b.db.sales_history(b.pid) == []


def test_sales_exclude_redemption_and_handle_uncertainty():
    from app.services.tbank_sales import sale_history
    def op(kind, units, hours, figi):
        return dict(trade(kind, hours, figi=figi, assetUid='shared'),
                    operation_type='OPERATION_TYPE_' + kind, cash_flow=dict(units=units, currency='rub'),
                    commission=dict(units='-1', currency='rub'))
    entries = [op("SELL", 500, -1, 'market'), op("BUY", -480, -2, 'placement')]
    assert sale_history(entries, [], {"A"}) == []
    assert sale_history(entries, [], set())[0]['profit'] == 18
    assert sale_history(entries, [dict(position("A"), figi="market")], set())[0]['profit'] is None
    entries[1]["cash_flow"]["currency"] = "usd"
    assert sale_history(entries, [], set())[0]['profit'] is None


@pytest.mark.parametrize("figi", [None, ""])
async def test_missing_fee_figi_keeps_sale_pending(broker, figi):
    b = broker
    b.hold()
    b.snapshot["positions"][0]["figi"] = "RUB"
    fee = trade("BROKER_FEE", -1, 0, payment=dict(units="-1", currency="rub"), figi=figi)
    if figi is None:
        del fee["figi"]
    b.journal["items"].insert(0, fee)
    result = await b.sync()
    assert result["removed"] == 0 and result["removed_candidates"] == ["A"]
    assert len(b.db.get_tbank_items(b.pid)) == 1


async def test_finance_private(broker, client, auth_headers, monkeypatch):
    from app.services import crypto_utils, tbank_finance
    url = f"/tbank/sync/finance?portfolio_id={broker.pid}"
    assert (await client.get(url)).status_code in (401, 403)
    monkeypatch.setattr(crypto_utils, "decrypt_and_maybe_migrate", lambda _: ("synthetic", None))

    async def fake(svc, account):
        assert account == "account"
        return {"xirr": 10}

    monkeypatch.setattr(tbank_finance, "load_report", fake)
    r = await client.get(url, headers=auth_headers)
    assert r.json() == {"xirr": 10} and "no-store" in r.headers["cache-control"]


async def test_mixed_exit_rolls_back_on_cash_write_failure(broker):
    b = broker
    b.hold()
    b.db.add_item("B", "bond", 6, 100, b.pid, source="tbank", figi="F-B")
    with b.db._connect() as conn:
        conn.execute(f"""CREATE TRIGGER fail_cash BEFORE UPDATE OF cash_balance ON portfolio_sync
                         WHEN NEW.portfolio_id={int(b.pid)} BEGIN SELECT RAISE(ABORT, 'cash'); END""")
    try:
        result = await b.sync()
        assert result["removed"] == 0
        assert {i["ticker"] for i in b.db.get_tbank_items(b.pid)} == {"A", "B"}
        assert not b.db.sales_history(b.pid)
    finally:
        with b.db._connect() as conn:
            conn.execute("DROP TRIGGER fail_cash")


@pytest.mark.parametrize("missing_fee_figi", [False, True])
async def test_mixed_exit_finances(broker, missing_fee_figi):
    b = broker
    b.hold()
    b.db.add_item("B", "bond", 6, 100, b.pid, source="tbank", figi="F-B")
    for op, amount in zip(b.journal["items"], (9900, -9000)):
        op.update(payment=dict(units=str(amount), currency="rub"), commission=dict(units="-1", currency="rub"))
    # A complete sale for B does not match its local quantity: never book it as confirmed.
    b.journal["items"].extend([dict(op, id="b" + op["id"], ticker="B", figi="F-B", assetUid="uid-b")
                               for op in b.journal["items"][:2]])
    if missing_fee_figi:
        fee = trade("BROKER_FEE", -1, 0, ticker="B", assetUid="uid-b", payment=dict(units="-1", currency="rub"))
        del fee["figi"]
        b.journal["items"].insert(0, fee)
    for expected in (1, 0):
        result = await b.sync()
        assert result["removed"] == expected and result["removed_candidates"] == ["B"]
        assert b.db.sales_profit(b.pid) == 898
        assert json.loads(b.db.get_sync_config(b.pid)["cash_balance"]) == [{"currency": "RUB", "amount": 12}]


async def test_proven_exit_closes_while_ambiguous_ticker_stays_pending(broker):
    """One unproven ticker must not pin a reconciled sale in manual review."""
    b = broker
    b.hold()
    b.db.add_item("B", "bond", 6, 100, b.pid, source="tbank", figi="F-B")
    b.db.update_sync_status(b.pid, b.seen, "PENDING_REMOVAL:B")
    result = await b.sync()
    assert result["removed"] == 1 and result["removed_candidates"] == ["B"]
    assert [i["ticker"] for i in b.db.get_tbank_items(b.pid)] == ["B"]
    status = (await b.request("status")).json()
    assert status["pending_removal"] == ["B"] and not status["last_sync_error"]


async def test_multifill_sale_with_tied_timestamps_closes(broker):
    """A multi-fill order reports one execution time for every partial fill."""
    b = broker
    b.hold()
    sell = b.journal["items"][0]
    when = sell["date"]
    sell["tradesInfo"] = {"trades": [
        {"num": "t1", "date": when, "quantity": "4"},
        {"num": "t2", "date": when, "quantity": "6"},
    ]}
    result = await b.sync()
    assert result["removed"] == 1 and not result["removed_candidates"]
    assert not b.db.get_tbank_items(b.pid)


async def test_historical_proven_exit_closes_without_fresh_sale(broker):
    """A sale executed before the previous observation is still a proven exit."""
    b = broker
    b.hold()
    b.journal["items"] = [trade("SELL", -6), b.journal_buy,
                          trade("COUPON", -6.5, payment={"units": "48"})]
    result = await b.sync()
    assert result["removed"] == 1 and not result["removed_candidates"]
    assert not b.db.get_tbank_items(b.pid)


async def test_historical_exit_with_stale_row_stays_pending(broker):
    """The local row must match the holdings right before the first sale."""
    b = broker
    b.hold(7)
    b.journal["items"] = [trade("SELL", -6), b.journal_buy,
                          trade("COUPON", -6.5, payment={"units": "48"})]
    result = await b.sync()
    assert result["removed"] == 0 and result["removed_candidates"] == ["A"]
    assert b.db.get_tbank_items(b.pid)


async def test_board_change_figi_reconciles_full_exit(broker):
    """Purchases under the old board FIGI reconcile with the sale under the new one."""
    b = broker
    b.hold()
    old_buy = dict(b.journal_buy, figi="F-OLD")
    b.journal["items"] = [b.journal["items"][0], old_buy,
                          trade("COUPON", -5, payment={"units": "48"})]
    result = await b.sync()
    assert result["removed"] == 1 and not result["removed_candidates"]
    assert not b.db.get_tbank_items(b.pid)


async def test_board_change_with_transfer_stays_pending(broker):
    b = broker
    b.hold()
    old_buy = dict(b.journal_buy, figi="F-OLD")
    b.journal["items"] = [b.journal["items"][0], old_buy,
                          trade("INPUT_SECURITIES", -8, figi="F-OLD"),
                          trade("COUPON", -5, payment={"units": "48"})]
    result = await b.sync()
    assert result["removed"] == 0 and result["removed_candidates"] == ["A"]
    assert b.db.get_tbank_items(b.pid)


async def test_staged_sale_with_intermediate_row_closes(broker):
    """A row frozen mid-exit by staged sales matches a sale boundary."""
    b = broker
    b.hold(6)
    b.journal["items"] = [trade("SELL", -5, 6), trade("SELL", -6, 4), b.journal_buy,
                          trade("COUPON", -6.5, payment={"units": "48"})]
    result = await b.sync()
    assert result["removed"] == 1 and not result["removed_candidates"]
    assert not b.db.get_tbank_items(b.pid)


async def test_staged_sale_with_full_row_closes(broker):
    """Both staged sales missed the sync window; the row still shows the full lot."""
    b = broker
    b.hold(10)
    b.journal["items"] = [trade("SELL", -5, 6), trade("SELL", -6, 4), b.journal_buy,
                          trade("COUPON", -6.5, payment={"units": "48"})]
    result = await b.sync()
    assert result["removed"] == 1 and not result["removed_candidates"]
    assert not b.db.get_tbank_items(b.pid)


async def test_staged_sale_with_unrelated_row_stays_pending(broker):
    b = broker
    b.hold(7)
    b.journal["items"] = [trade("SELL", -5, 6), trade("SELL", -6, 4), b.journal_buy,
                          trade("COUPON", -6.5, payment={"units": "48"})]
    result = await b.sync()
    assert result["removed"] == 0 and result["removed_candidates"] == ["A"]
    assert b.db.get_tbank_items(b.pid)


async def test_pending_endpoint_lists_only_owned_sync_portfolios(broker, client, auth_headers):
    b = broker
    b.hold()
    b.journal["items"] = []
    assert (await b.sync())["removed_candidates"] == ["A"]
    from app.services.auth_service import auth_service
    other = auth_service.register("pending_other", "synthetic")
    other_pid = b.db.create_portfolio(other["user_id"], "Other sync")
    b.db.upsert_sync_config(other_pid, "fake", "test", "account", True)
    b.db.update_sync_status(other_pid, b.seen, "PENDING_REMOVAL:Z")
    try:
        r = await client.get("/tbank/sync/pending", headers=auth_headers)
        assert r.status_code == 200
        items = r.json()["items"]
        assert {"portfolio_id": b.pid, "name": "Synthetic T-Bank", "tickers": ["A"]} in items
        assert all(i["portfolio_id"] != other_pid for i in items)
        r2 = await client.get("/tbank/sync/pending",
                              headers={"Authorization": "Bearer " + other["access_token"]})
        assert r2.json()["items"] == [
            {"portfolio_id": other_pid, "name": "Other sync", "tickers": ["Z"]}]
        assert (await client.get("/tbank/sync/pending")).status_code in (401, 403)
    finally:
        b.db.delete_portfolio(other_pid)


async def test_report_checked_by_sync_and_table(broker, client, auth_headers):
    b = broker
    orders, evidence = [], []
    for kind, h, value, commission in [('BUY', -5, -100, 1), ('SELL', -1, 125, 0)]:
        op = trade(kind, h, assetUid='asset', payment=dict(currency='rub', units=value))
        op['tradesInfo']['trades'][0]['num'] = str(h)
        orders.append(op)
        evidence.append(dict(tradeId=str(h), tradeDatetime=op['date'], figi='F-A', quantity='10',
                             direction='Покупка' if kind == 'BUY' else 'Продажа',
                             totalOrderAmount=dict(currency='rub', units=abs(value)),
                             brokerCommission=dict(currency='rub', units=commission)))
    b.journal['items'] = orders
    assert (await b.sync())['ok']
    assert b.db.sales_profit(b.pid) == 0
    with b.db._connect() as conn:
        conn.execute("INSERT INTO tbank_sale_reports VALUES (?,?,?,?)",
                     (b.pid, 'account', 'asset', json.dumps(dict(fills=evidence))))
    for _ in range(2):
        assert (await b.sync())['ok']
        url = f'/tbank/sync/sales?portfolio_id={b.pid}'
        row, = (await client.get(url, headers=auth_headers)).json()['items']
        assert row['profit'] == 24 and row['verified'] and row['included'] and not row['provisional']
        assert 'fills' not in row and 'assetUid' not in row
        assert (await client.get(f"/portfolios/{b.pid}/table", headers=auth_headers)).json()['sales_profit'] == 24
    b.db.upsert_sync_config(b.pid, 'fake', 'test', 'other', True)
    assert not b.db.sales_history(b.pid)
