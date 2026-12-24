"""Pro billing via YooKassa (one-off month/year payments)."""
import ipaddress
import logging
import re
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.api.deps import get_current_user
from app.config import settings
from app.services import yookassa_service
from app.services.storage_service import storage_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/billing", tags=["billing"])

# Official YooKassa notification source ranges (docs → "IP-адреса ЮKassa").
# Webhooks arriving from outside these are rejected before any outbound call.
_YOOKASSA_NETWORKS = [
    ipaddress.ip_network(n) for n in (
        "185.71.76.0/27", "185.71.77.0/27", "77.75.153.0/25",
        "77.75.156.11/32", "77.75.156.35/32", "77.75.154.128/25",
        "2a02:5180::/32",
    )
]

# YooKassa payment ids are UUIDs with a couple of dashes turned into dots in
# some SDKs, but the canonical form is a plain UUID. Reject anything else early
# so a forged id never triggers an outbound get_payment lookup.
_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I
)


def _ip_allowed(client_ip: str) -> bool:
    """True if the request comes from an official YooKassa subnet."""
    if not client_ip:
        return False
    try:
        addr = ipaddress.ip_address(client_ip)
    except ValueError:
        return False
    return any(addr in net for net in _YOOKASSA_NETWORKS)


@router.get("/config")
async def billing_config() -> dict:
    """Public: prices + whether billing is enabled (UI hides buttons if not)."""
    return {
        "enabled": yookassa_service.enabled() and settings.pro_purchase_enabled,
        "donations_enabled": yookassa_service.enabled(),
        "price_month": settings.pro_price_month,
        "price_year": settings.pro_price_year,
    }


class CreatePaymentInput(BaseModel):
    plan: str  # "month" | "year"


@router.post("/create")
async def billing_create(
    payload: CreatePaymentInput,
    current_user: dict = Depends(get_current_user),
) -> dict:
    """Create a YooKassa payment and return the confirmation URL to redirect to."""
    if not yookassa_service.enabled() or not settings.pro_purchase_enabled:
        raise HTTPException(status_code=503, detail="Оплата временно недоступна")
    if payload.plan not in yookassa_service.PLANS:
        raise HTTPException(status_code=400, detail="Неизвестный тариф")
    if not storage_service.check_rate_limit(f"pro-buy:{current_user['sub']}", 3600, 10) or not storage_service.check_rate_limit("pro-buy-global", 60, 30):
        raise HTTPException(429, "Слишком много запросов на оплату")
    result = await yookassa_service.create_payment(
        current_user["sub"], payload.plan, idempotence_key=str(uuid.uuid4())
    )
    if not result or not result.get("confirmation_url"):
        raise HTTPException(status_code=502, detail="Не удалось создать платёж")
    logger.info("AUDIT billing_create: user_id=%s plan=%s payment_id=%s",
                current_user["sub"], payload.plan, result.get("id"))
    return {"confirmation_url": result["confirmation_url"], "payment_id": result["id"]}


DONATION_MIN_RUB = 50
DONATION_MAX_RUB = 50_000


class DonateInput(BaseModel):
    amount: int = Field(ge=DONATION_MIN_RUB, le=DONATION_MAX_RUB)


@router.post("/donate")
async def billing_donate(
    payload: DonateInput,
    current_user: dict = Depends(get_current_user),
) -> dict:
    """Пожертвование проекту через ЮKassa: платёж на произвольную сумму, Pro не выдаётся."""
    if not yookassa_service.enabled():
        raise HTTPException(status_code=503, detail="Оплата временно недоступна")
    if not storage_service.check_rate_limit(f"donate:{current_user['sub']}", 3600, 10):
        raise HTTPException(status_code=429, detail="Слишком много попыток. Попробуйте позже.")
    result = await yookassa_service.create_donation(
        current_user["sub"], payload.amount, idempotence_key=str(uuid.uuid4())
    )
    if not result or not result.get("confirmation_url"):
        raise HTTPException(status_code=502, detail="Не удалось создать платёж")
    logger.info("AUDIT donate_create: user_id=%s amount=%d payment_id=%s",
                current_user["sub"], payload.amount, result.get("id"))
    return {"confirmation_url": result["confirmation_url"], "payment_id": result["id"]}


def _record_donation(payment: dict) -> bool:
    """Записать успешное пожертвование (для учёта НПД и выручки). Pro НЕ выдаётся.

    Сумма — из проверенного платежа ЮKassa, не из тела уведомления.
    """
    if not payment or payment.get("status") != "succeeded":
        return False
    meta = payment.get("metadata") or {}
    try:
        user_id = int(meta.get("user_id"))
        amount = float((payment.get("amount") or {}).get("value"))
    except (TypeError, ValueError):
        return False
    payment_id = str(payment.get("id") or "")
    if not payment_id or amount <= 0:
        return False
    user = storage_service.get_user_by_id(user_id)
    if storage_service.record_pro_payment(
        payment_id=payment_id, user_id=user_id,
        username=(user or {}).get("username", ""),
        plan="donation", amount=amount, status="succeeded",
    ):
        logger.info("AUDIT donation_received: user_id=%d amount=%.0f payment_id=%s", user_id, amount, payment_id)
    return True


def _grant_pro_from_payment(payment: dict) -> bool:
    """Apply only the current state fetched directly from the provider."""
    from decimal import Decimal, InvalidOperation
    if not payment or payment.get("status") not in ("succeeded", "canceled") or not payment.get("id"):
        return False
    meta = payment.get("metadata") or {}
    plan = meta.get("plan")
    if plan not in yookassa_service.PLANS:
        return False
    amount, days = yookassa_service.PLANS[plan]
    status = payment["status"]
    try:
        user_id = int(meta["user_id"])
        paid = payment["amount"]
        total = Decimal(paid["value"])
        if paid["currency"] != "RUB" or not total.is_finite() or total <= 0:
            return False
        refund = payment.get("refunded_amount")
        if refund:
            returned = Decimal(refund["value"])
            if refund["currency"] != "RUB" or not returned.is_finite() or not 0 <= returned <= total:
                return False
            if returned == total:
                status = "refunded"
            elif returned:
                logger.warning("AUDIT partial refund requires review user_id=%d", user_id)
        if status == "succeeded" and total != Decimal(str(amount)):
            return False
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return False
    applied = storage_service.apply_pro_payment(payment["id"], user_id, plan, float(total), days, status)
    logger.info("AUDIT pro_payment user_id=%d status=%s applied=%s", user_id, status, applied)
    return applied


@router.post("/webhook")
async def billing_webhook(request: Request) -> dict:
    """YooKassa notification. Untrusted input — we RE-FETCH the payment by id and
    verify its real status before granting Pro (never trust the webhook body).

    Hardening (DoS-amplification): only official YooKassa IPs may reach the
    outbound get_payment lookup, per-IP rate-limited, and a forged id that
    doesn't look like a YooKassa UUID is rejected before any external call."""
    client_ip = request.client.host if request.client else ""

    # (1) IP-allowlist — official YooKassa subnets only (toggleable for dev).
    if settings.yookassa_webhook_ip_check and not _ip_allowed(client_ip):
        logger.warning("billing_webhook rejected: untrusted ip=%s", client_ip)
        raise HTTPException(status_code=403, detail="forbidden")

    # (2) Per-IP rate limit (60/hour) to cap load on us and the YooKassa API.
    if client_ip and not storage_service.check_rate_limit(
        f"billing_webhook:ip:{client_ip}", 3600, 60
    ):
        logger.warning("billing_webhook rate limit exceeded ip=%s", client_ip)
        raise HTTPException(status_code=429, detail="too many requests")

    try:
        body = await request.json()
    except Exception:
        return {"ok": True}  # always 200 so YooKassa doesn't retry-storm
    if not isinstance(body, dict) or not isinstance(body.get("object"), dict):
        return {"ok": True}
    obj = body["object"]
    refund = body.get("event") == "refund.succeeded"
    payment_id = obj.get("payment_id" if refund else "id")
    # (3) Bail out before any outbound call if the id isn't a YooKassa UUID.
    if not isinstance(payment_id, str) or not _UUID_RE.fullmatch(payment_id):
        return {"ok": True}
    verified = await yookassa_service.get_payment(payment_id)
    if not verified or verified.get("id") != payment_id or (refund and not verified.get("refunded_amount")):
        raise HTTPException(503, "Не удалось проверить состояние платежа")
    if (verified.get("metadata") or {}).get("kind") == "donation":
        _record_donation(verified)
    elif not _grant_pro_from_payment(verified) and refund:
        raise HTTPException(503, "Не удалось применить возврат")
    return {"ok": True}


async def reconcile_paid_batch(after: str) -> str:
    """Recheck only attributable active grants in case a refund notification was missed."""
    ids = storage_service.active_payment_ids(after)
    for payment_id in ids:
        verified = await yookassa_service.get_payment(payment_id)
        if verified and verified.get("id") == payment_id:
            _grant_pro_from_payment(verified)
    return ids[-1] if len(ids) == 50 else ""


async def payment_review_loop():
    import asyncio
    after = ""
    while True:
        await asyncio.sleep(300 if after else 3600)
        try:
            if yookassa_service.enabled():
                after = await reconcile_paid_batch(after)
        except Exception:
            logger.exception("Payment reconciliation failed")
