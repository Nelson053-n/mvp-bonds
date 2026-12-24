import csv
import io
import time
import uuid
from datetime import date, timedelta

import httpx
import pytest

from app.api import billing
from app.services import telegram_bot_service as tg
from app.services.auth_service import auth_service
from app.services.storage_service import storage_service as db


@pytest.fixture(autouse=True)
def fresh_limits():
    with db._connect() as conn:
        conn.execute("DELETE FROM rate_limits")
    yield
    with db._connect() as conn:
        conn.execute("DELETE FROM rate_limits")


async def test_bot_identity_before_nonce(client, monkeypatch):
    bot = tg.telegram_bot_service
    monkeypatch.setattr(bot, "_resolve_token", lambda: "synthetic")
    monkeypatch.setattr(tg.settings, "tg_bot_username", "expected_bot")
    identity = dict(is_bot=True, username="different_bot")

    def check(request):
        assert request.url.path.endswith("/getMe")
        return httpx.Response(200, json=dict(ok=True, result=identity))

    monkeypatch.setattr(tg, "telegram_transport", lambda: httpx.MockTransport(check))
    user = auth_service.register("identity181", "synthetic")
    args = dict(headers={"Authorization": "Bearer " + user["access_token"]},
                json={"current_password": "synthetic"})
    assert (await client.post("/auth/me/telegram/link", **args)).status_code == 503
    assert not db.has_tg_link_nonce(user["user_id"], int(time.time()))
    identity.update(username="expected_bot")
    result = await client.post("/auth/me/telegram/link", **args)
    assert result.json()["url"].startswith("https://t.me/expected_bot?")
    nonce = result.json()["url"].split("link_", 1)[1]
    monkeypatch.setattr(bot, "_resolve_token", lambda: "rotated")
    assert db.consume_tg_link_nonce(bot.link_digest(nonce), int(time.time())) is None


def test_login_limit_is_source_scoped(monkeypatch):
    auth_service.register("rate181", "synthetic")
    monkeypatch.setattr(auth_service, "_LOGIN_RATE_MAX", 1)
    assert not auth_service.login("rate181", "wrong", "192.0.2.1")
    assert not auth_service.login("rate181", "synthetic", "192.0.2.1")
    assert auth_service.login("rate181", "synthetic", "192.0.2.2")


async def test_csv_safe_names(client, auth_headers):
    pid = db.create_portfolio(1, " =1+1")
    try:
        db.add_item("TEST181", "bond", 1, 900, pid)
        r = await client.get("/portfolios/export-all", headers=auth_headers)
        rows = list(csv.DictReader(io.StringIO(r.content.decode("utf-8-sig"))))
        assert next(row for row in rows if row["ticker"] == "TEST181")["portfolio_name"] == "' =1+1"
    finally:
        db.delete_portfolio(pid)


async def test_waitlist_charges_invalid_requests(client):
    assert (await client.post("/waitlist", content=b"x" * 2049)).status_code == 413
    for _ in range(9):
        assert (await client.post("/waitlist", content=b"{")).status_code == 400
    assert (await client.post("/waitlist", content=b"{")).status_code == 429


def payment(uid):
    price = billing.yookassa_service.PLANS["month"][0]
    return dict(id=str(uuid.uuid4()), status="succeeded", metadata=dict(user_id=str(uid), plan="month"),
                amount=dict(currency="RUB", value=str(price)))


async def test_refund_replay_and_missed_event(client, monkeypatch):
    uid = db.create_user("refund181", "synthetic")
    until = lambda: db.get_user_by_id(uid)["pro_until"]
    trial = until()
    first, second = payment(uid), payment(uid)
    assert billing._grant_pro_from_payment(first)
    once = until()
    assert billing._grant_pro_from_payment(second) and until() > once

    async def lookup(pid):
        return {p["id"]: p for p in (first, second)}.get(pid)

    monkeypatch.setattr(billing.yookassa_service, "get_payment", lookup)
    monkeypatch.setattr(billing.settings, "yookassa_webhook_ip_check", False)
    event = {"event": "refund.succeeded", "object": {"id": str(uuid.uuid4()), "payment_id": first["id"]}}
    assert (await client.post("/billing/webhook", json=event)).status_code == 503
    assert until() > once
    first["refunded_amount"] = first["amount"]
    for _ in range(2):
        assert (await client.post("/billing/webhook", json=event)).status_code == 200
        assert until() == once
    assert billing._grant_pro_from_payment({**first, "refunded_amount": None}) and until() == once
    second["refunded_amount"] = second["amount"]
    await billing.reconcile_paid_batch("")
    assert until() == trial
    with db._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM pro_payments WHERE user_id=? AND status='refunded'",
                            (uid,)).fetchone()[0] == 2


@pytest.mark.parametrize("access", ["manual", "lifetime", "paid"])
def test_cancellation_respects_other_access(access):
    uid = db.create_user("cancel181_" + access, "synthetic")
    db.set_user_pro(uid, False)
    p = payment(uid)
    assert billing._grant_pro_from_payment(p)
    assert db.get_user_by_id(uid)["is_pro"]
    until = (date.today() + timedelta(days=180)).isoformat() if access == "manual" else None
    if access != "paid":
        db.set_user_pro(uid, True, until)
    assert billing._grant_pro_from_payment({**p, "status": "canceled"})
    user = db.get_user_by_id(uid)
    assert user["is_pro"] == (access != "paid") and user["pro_until"] == until


async def test_streamed_history_budget(monkeypatch):
    from app.services import tbank_service as service
    monkeypatch.setattr(service, "_HISTORY_BYTES", 256)
    transport = httpx.MockTransport(lambda _: httpx.Response(200, content=b"x" * 257))
    async with httpx.AsyncClient(transport=transport) as client:
        monkeypatch.setattr(service, "_get_client", lambda: client)
        with pytest.raises(service.HistoryLimit):
            await service.TBankService("synthetic").get_operations("account", "", "")


async def test_history_deadline(monkeypatch):
    from app.services import tbank_service as service
    monkeypatch.setattr(service, "_HISTORY_SECONDS", 0)
    with pytest.raises(service.HistoryLimit):
        await service.TBankService("synthetic").get_operations("account", "", "")
