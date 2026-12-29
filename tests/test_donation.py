"""Пожертвования через ЮKassa: платёж на выбранную сумму, Pro не выдаётся."""
import pytest
import httpx
from fastapi import FastAPI
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from app.api import billing
from app.services import yookassa_service as yk
from app.services.storage_service import storage_service

PID = "2c1d9a3e-000f-5000-8000-1b2c3d4e5f60"


@pytest.fixture(autouse=True)
def _clean():
    with storage_service._connect() as conn:
        conn.execute("DELETE FROM pro_payments")
        conn.execute("DELETE FROM rate_limits")
        conn.commit()
    yield


@pytest.fixture
def created(monkeypatch):
    calls: list = []

    async def fake_create(user_id, amount, idempotence_key):
        calls.append((user_id, amount))
        return {"id": PID, "confirmation_url": "https://yookassa.example/pay"}

    monkeypatch.setattr(yk, "enabled", lambda: True)
    monkeypatch.setattr(yk, "create_donation", fake_create)
    return calls


async def test_donate_returns_confirmation_url(client, auth_headers, created) -> None:
    r = await client.post("/billing/donate", headers=auth_headers, json={"amount": 300})
    assert r.status_code == 200
    assert r.json()["confirmation_url"] == "https://yookassa.example/pay"
    assert created == [(1, 300)]


async def test_donations_remain_available_with_paid_pro_disabled(client, auth_headers, created, monkeypatch) -> None:
    monkeypatch.setattr(billing.settings, "pro_purchase_enabled", False)
    config = (await client.get("/billing/config")).json()
    assert config["enabled"] is False
    assert config["donations_enabled"] is True
    assert (await client.post("/billing/create", headers=auth_headers, json={"plan": "year"})).status_code == 503
    assert (await client.post("/billing/donate", headers=auth_headers, json={"amount": 300})).status_code == 200
    assert created == [(1, 300)]


@pytest.mark.parametrize("amount", [0, 49, 50_001, -5])
async def test_donate_rejects_bad_amount(client, auth_headers, created, amount) -> None:
    r = await client.post("/billing/donate", headers=auth_headers, json={"amount": amount})
    assert r.status_code == 422 and not created


async def test_donate_requires_login_and_billing(client, auth_headers, monkeypatch) -> None:
    assert (await client.post("/billing/donate", json={"amount": 100})).status_code in (401, 403)
    monkeypatch.setattr(yk, "enabled", lambda: False)
    assert (await client.post("/billing/donate", headers=auth_headers, json={"amount": 100})).status_code == 503


async def test_donate_rate_limited(client, auth_headers, created) -> None:
    for _ in range(10):
        assert (await client.post("/billing/donate", headers=auth_headers, json={"amount": 100})).status_code == 200
    assert (await client.post("/billing/donate", headers=auth_headers, json={"amount": 100})).status_code == 429


async def test_create_donation_body(monkeypatch) -> None:
    sent: dict = {}

    async def fake__create(body, key):
        sent.update(body)
        return {"id": PID, "confirmation_url": "u"}

    monkeypatch.setattr(yk, "enabled", lambda: True)
    monkeypatch.setattr(yk, "_create", fake__create)
    await yk.create_donation(7, 250, "k")
    assert sent["amount"] == {"value": "250.00", "currency": "RUB"}
    assert sent["metadata"] == {"user_id": "7", "kind": "donation"}
    assert sent["capture"] is True and "donate=thanks" in sent["confirmation"]["return_url"]


def _payment(status="succeeded", value="300.00", kind="donation"):
    return {"id": PID, "status": status, "amount": {"value": value, "currency": "RUB"},
            "metadata": {"user_id": "1", "kind": kind}}


def test_donation_recorded_without_pro(monkeypatch) -> None:
    before = storage_service.get_user_by_id(1)["pro_until"]
    assert billing._record_donation(_payment()) is True
    rows = storage_service.get_pro_payments()
    assert len(rows) == 1 and rows[0]["plan"] == "donation" and rows[0]["amount"] == 300.0
    assert storage_service.get_user_by_id(1)["pro_until"] == before  # Pro не менялся


def test_donation_duplicate_notification_recorded_once() -> None:
    billing._record_donation(_payment())
    billing._record_donation(_payment())
    assert len(storage_service.get_pro_payments()) == 1


@pytest.mark.parametrize("payment", [_payment(status="pending"), _payment(status="canceled"), _payment(value="0.00")])
def test_donation_not_recorded_unless_succeeded(payment) -> None:
    assert billing._record_donation(payment) is False
    assert storage_service.get_pro_payments() == []


async def test_webhook_routes_donation_not_to_pro(client, monkeypatch) -> None:
    granted, recorded = [], []

    async def fake_get(pid):
        return _payment()

    monkeypatch.setattr(billing.settings, "yookassa_webhook_ip_check", False)
    monkeypatch.setattr(yk, "get_payment", fake_get)
    monkeypatch.setattr(billing, "_grant_pro_from_payment", lambda p: granted.append(p))
    monkeypatch.setattr(billing, "_record_donation", lambda p: recorded.append(p))
    r = await client.post("/billing/webhook", json={"object": {"id": PID}})
    assert r.status_code == 200
    assert recorded and not granted


@pytest.mark.parametrize("peer,forwarded,expected", [
    ("172.20.0.1", "185.71.76.1", 200),
    ("172.20.0.1", "198.51.100.20", 403),
    ("198.51.100.20", "185.71.76.1", 403),
])
async def test_webhook_trusts_only_exact_local_proxy(monkeypatch, peer, forwarded, expected) -> None:
    monkeypatch.setattr(billing.settings, "yookassa_webhook_ip_check", True)
    inner = FastAPI()
    inner.include_router(billing.router)
    app = ProxyHeadersMiddleware(inner, trusted_hosts=["172.20.0.1"])
    transport = httpx.ASGITransport(app=app, client=(peer, 12345))
    async with httpx.AsyncClient(transport=transport, base_url="https://bondai.test") as c:
        response = await c.post("/billing/webhook", headers={"X-Forwarded-For": forwarded}, json={})
    assert response.status_code == expected


@pytest.mark.parametrize("plan", ["donation", "month"])
async def test_refunds_net_revenue_replay_and_reconciliation(client, monkeypatch, plan):
    uid = storage_service.create_user("refund182_" + plan, "fixture")
    prior = storage_service.get_user_by_id(uid)["pro_until"]
    amount = 300 if plan == "donation" else yk.PLANS[plan][0]
    p = _payment(value=str(amount))
    p["metadata"] = {"user_id": str(uid), **({"kind": plan} if plan == "donation" else {"plan": plan})}

    async def get(pid):
        assert pid == PID
        return p
    monkeypatch.setattr(yk, "get_payment", get)
    monkeypatch.setattr(billing.settings, "yookassa_webhook_ip_check", False)
    async def notify(refund=None):
        event = {"event": "payment.succeeded", "object": {"id": PID}}
        if refund is not None:
            event = {"event": "refund.succeeded", "object": {"payment_id": PID}}
            p["refunded_amount"] = {"currency": "RUB", "value": str(refund)}
        return (await client.post("/billing/webhook", json=event)).status_code

    assert await notify() == 200
    active = storage_service.get_user_by_id(uid)["pro_until"]
    assert (active == prior) == (plan == "donation")
    assert await notify("0.00") == 503
    assert await notify("12.345") == 503
    for returned in ["12.34", "12.34", "5.00"]:
        assert await notify(returned) == 200
        assert storage_service.get_revenue_by_day(1)["total"] == round(amount - 12.34, 2)
        assert storage_service.get_user_by_id(uid)["pro_until"] == active
    p["refunded_amount"] = p["amount"]
    await billing.reconcile_paid_batch("")
    assert storage_service.get_revenue_by_day(1)["total"] == 0
    assert await notify(amount) == 200
    p.pop("refunded_amount")
    assert await notify() == 200
    row, = storage_service.get_pro_payments()
    assert row["amount"] == amount and row["refunded"] == amount and row["net"] == 0
    assert row["status"] == "refunded"
    assert storage_service.get_user_by_id(uid)["pro_until"] == prior


async def test_legacy_payment_review_preserves_manual_access(monkeypatch):
    uid = storage_service.create_user("legacy182", "fixture")
    storage_service.set_user_pro(uid, True, "2031-01-01")
    storage_service.record_pro_payment(PID, uid, "legacy182", "month", 199, "succeeded")
    async def get(pid):
        p = _payment(value="199")
        p.update(metadata={"user_id": str(uid), "plan": "month"}, refunded_amount=p["amount"])
        return p
    monkeypatch.setattr(yk, "get_payment", get)
    await billing.reconcile_paid_batch("")
    row, = storage_service.get_pro_payments()
    assert row["status"] == "refunded" and row["review_required"]
    assert storage_service.get_user_by_id(uid)["pro_until"] == "2031-01-01"



def test_revenue_by_day_window_anchors_to_utc_not_host_date(monkeypatch) -> None:
    """A host whose local date is ahead of UTC must not drop today's payments."""
    from datetime import date as real_date, datetime, timedelta, timezone
    assert billing._record_donation(_payment()) is True

    class ShiftedDate(real_date):
        @classmethod
        def today(cls):
            return datetime.now(timezone.utc).date() + timedelta(days=1)

    monkeypatch.setattr('datetime.date', ShiftedDate)
    assert storage_service.get_revenue_by_day(1)['total'] == 300.0
