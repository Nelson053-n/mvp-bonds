"""T-Bank Invest API import and auto-sync endpoints."""

import json
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field

from app.api.deps import get_current_user, user_can_autosync, FREE_AUTOSYNC_DAYS, portfolio_limit_refusal
from app.config import settings as app_settings
from app.services.cache_service import cache_service
from app.services.crypto_utils import encrypt_token
from app.services.moex_service import moex_service
from app.services.storage_service import storage_service
from app.services.tbank_service import TBankError, TBankService
from app.services.tbank_sync_service import (
    COUPON_WARNINGS, do_sync_one, parse_pending_removal, sync_error_text, sync_status_message,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/tbank", tags=["tbank"])


class TBankTokenInput(BaseModel):
    token: str = Field(..., min_length=10, max_length=500)


class TBankPreviewInput(BaseModel):
    token: str = Field(..., min_length=10, max_length=500)
    account_id: str = Field(..., min_length=1, max_length=100)


class TBankImportInput(BaseModel):
    token: str = Field(..., min_length=10, max_length=500)
    account_id: str = Field(..., min_length=1, max_length=100)
    bonds_only: bool = False


def _unique_portfolio_name(user_id: int, base_name: str) -> str:
    """Return base_name, or base_name (2), (3), etc. if already taken."""
    existing = {p["name"] for p in storage_service.get_portfolios(user_id)}
    if base_name not in existing:
        return base_name
    for i in range(2, 100):
        candidate = f"{base_name} ({i})"
        if candidate not in existing:
            return candidate
    return f"{base_name} ({100})"


@router.post("/accounts")
async def list_tbank_accounts(
    payload: TBankTokenInput,
    current_user: dict = Depends(get_current_user),
) -> dict:
    """List T-Bank broker accounts for the given read-only token."""
    svc = TBankService(payload.token)
    try:
        accounts = await svc.get_accounts()
    except TBankError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc
    except Exception as exc:
        logger.exception("Unexpected error listing T-Bank accounts")
        raise HTTPException(status_code=500, detail="Ошибка подключения к Т-Банк API") from exc
    return {"accounts": accounts}


@router.post("/preview")
async def preview_tbank_portfolio(
    payload: TBankPreviewInput,
    current_user: dict = Depends(get_current_user),
) -> dict:
    """Preview T-Bank account: count bonds and stocks before import."""
    svc = TBankService(payload.token)
    try:
        items = await svc.import_account(payload.account_id)
    except TBankError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc
    except Exception as exc:
        logger.exception("Unexpected error previewing T-Bank portfolio")
        raise HTTPException(status_code=500, detail="Ошибка получения данных портфеля") from exc

    bonds = [i for i in items if i["instrument_type"] == "bond"]
    stocks = [i for i in items if i["instrument_type"] == "stock"]

    return {
        "total": len(items),
        "bonds": len(bonds),
        "stocks": len(stocks),
    }


@router.post("/import")
async def import_tbank_portfolio(
    payload: TBankImportInput,
    current_user: dict = Depends(get_current_user),
) -> dict:
    """Import a T-Bank account as a new portfolio."""
    user_id = current_user["sub"]

    # Тот же лимит тарифа, что при обычном создании: раньше здесь стоял только
    # общий Pro-потолок, и free-пользователь обходил free_max_portfolios (M6).
    refusal = portfolio_limit_refusal(current_user)
    if refusal:
        raise HTTPException(status_code=400, detail=refusal)

    svc = TBankService(payload.token)

    try:
        accounts = await svc.get_accounts()
    except TBankError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc
    except Exception as exc:
        logger.exception("Unexpected error listing T-Bank accounts")
        raise HTTPException(status_code=500, detail="Ошибка подключения к Т-Банк API") from exc

    account = next((a for a in accounts if a["id"] == payload.account_id), None)
    if account is None:
        raise HTTPException(status_code=400, detail="Счёт не найден")

    base_name = f"Т-Банк: {account['name']}" if account["name"] else "Т-Банк"
    portfolio_name = _unique_portfolio_name(user_id, base_name)

    try:
        items = await svc.import_account(payload.account_id)
    except TBankError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc
    except Exception as exc:
        logger.exception("Unexpected error importing T-Bank portfolio")
        raise HTTPException(status_code=500, detail="Ошибка получения данных портфеля") from exc

    if payload.bonds_only:
        items = [i for i in items if i["instrument_type"] == "bond"]

    if not items:
        raise HTTPException(status_code=400, detail="В счёте нет подходящих бумаг для импорта")

    if len(items) > app_settings.max_items_per_portfolio:
        raise HTTPException(400, "На счёте больше бумаг, чем допускает лимит портфеля")

    portfolio_id = storage_service.create_portfolio(user_id, portfolio_name, enforce_limit=True)

    added = 0
    errors: list[str] = []
    for item in items:
        try:
            storage_service.add_item(
                ticker=item["ticker"],
                instrument_type=item["instrument_type"],
                quantity=item["quantity"],
                purchase_price=item["purchase_price"],
                portfolio_id=portfolio_id,
                source="tbank",
                figi=item.get("figi"),
            )
            added += 1
        except Exception as exc:
            logger.warning("Failed to add item %s: %s", item["ticker"], exc)
            errors.append(item["ticker"])

    if added > 0:
        cache_service.invalidate(portfolio_id)

    logger.info(
        "AUDIT tbank_import: user_id=%d account_id=%s portfolio_id=%d added=%d errors=%d",
        user_id, payload.account_id, portfolio_id, added, len(errors),
    )

    return {
        "portfolio_id": portfolio_id,
        "portfolio_name": portfolio_name,
        "added": added,
        "errors": len(errors),
        "error_details": errors,
    }


# ── Auto-sync models ─────────────────────────────────────────────────────────

class TBankSyncEnableInput(BaseModel):
    portfolio_id: int
    token: str = Field(..., min_length=10, max_length=500)
    account_id: str = Field(..., min_length=1, max_length=100)
    bonds_only: bool = False


class TBankSyncDisableInput(BaseModel):
    portfolio_id: int


class TBankSyncNowInput(BaseModel):
    portfolio_id: int


class TBankConfirmRemovalInput(BaseModel):
    portfolio_id: int
    tickers: Annotated[list[Annotated[str, Field(max_length=50)]], Field(max_length=200)]
    confirm: bool


def _get_portfolio_or_403(portfolio_id: int, user_id: int) -> dict:
    """Return portfolio dict or raise 403/404."""
    portfolio = storage_service.get_portfolio(portfolio_id)
    if not portfolio:
        raise HTTPException(status_code=404, detail="Портфель не найден")
    if portfolio["user_id"] != user_id:
        raise HTTPException(status_code=403, detail="Нет доступа к портфелю")
    return portfolio


def _charge_sync(user_id: int) -> None:
    if (not storage_service.check_rate_limit(f"broker-sync:{user_id}", 60, 6)
            or not storage_service.check_rate_limit("broker-sync-global", 60, 30)):
        raise HTTPException(429, "Повторите синхронизацию через минуту")


# ── Auto-sync endpoints ──────────────────────────────────────────────────────

@router.post("/sync/enable")
async def tbank_sync_enable(
    payload: TBankSyncEnableInput,
    current_user: dict = Depends(get_current_user),
) -> dict:
    """Enable auto-sync for a portfolio: validate token, save encrypted, run first sync."""
    user_id = current_user["sub"]
    _get_portfolio_or_403(payload.portfolio_id, user_id)

    if storage_service.accounting_enabled(payload.portfolio_id):
        raise HTTPException(409, 'Портфель ведётся вручную через журнал. Создайте отдельный портфель для брокера.')

    if not user_can_autosync(user_id):
        raise HTTPException(
            status_code=403,
            detail=f"Автосинхронизация бесплатна {FREE_AUTOSYNC_DAYS} дней после регистрации. "
                   "Оформите Pro, чтобы продолжить.",
        )

    _charge_sync(user_id)
    # Validate token
    svc = TBankService(payload.token)
    try:
        accounts = await svc.get_accounts()
    except TBankError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc
    except Exception as exc:
        logger.exception("Unexpected error validating T-Bank token for sync/enable")
        raise HTTPException(status_code=500, detail="Ошибка подключения к Т-Банк API") from exc

    if not any(a["id"] == payload.account_id for a in accounts):
        raise HTTPException(400, "Счёт не найден")
    existing = storage_service.get_sync_config(payload.portfolio_id)
    if existing and existing["tbank_account_id"] != payload.account_id:
        raise HTTPException(409, "Для другого счёта создайте отдельный портфель")

    # Encrypt and persist (uses the dedicated token-encryption key)
    token_enc = encrypt_token(payload.token)
    storage_service.upsert_sync_config(
        portfolio_id=payload.portfolio_id,
        tbank_token_enc=token_enc,
        tbank_token_prefix=payload.token[:4],
        tbank_account_id=payload.account_id,
        bonds_only=payload.bonds_only,
    )

    # Immediate first sync
    cfg = storage_service.get_sync_config(payload.portfolio_id)
    result: dict = {}
    sync_error: str | None = None
    try:
        result = await do_sync_one(payload.portfolio_id, cfg, source="manual")
    except TBankError as exc:
        sync_error = exc.message
    except Exception as exc:
        sync_error = str(exc)

    sync_error = sync_error or result.get("sync_error")
    cfg = storage_service.get_sync_config(payload.portfolio_id)
    return {
        "ok": not sync_error and not result.get("skipped"),
        "errors": result.get("errors", []),
        "skipped": result.get("skipped", False),
        "removed": result.get("removed", 0),
        "last_sync_at": cfg["last_sync_at"] if cfg else None,
        "masked_token": payload.token[:4] + "***",
        "added": result.get("added", 0),
        "updated": result.get("updated", 0),
        "removed_candidates": result.get("removed_candidates", []),
        "coupon_status": result.get("coupon_status"),
        "coupon_warning": COUPON_WARNINGS.get(result.get("coupon_status")),
        "sync_error": sync_error,
    }


@router.get("/sync/sales")
async def sales(response: Response, portfolio_id: int, current_user: dict = Depends(get_current_user)) -> dict:
    _get_portfolio_or_403(portfolio_id, current_user["sub"])
    response.headers["Cache-Control"] = "private, no-store"
    cfg = storage_service.get_sync_config(portfolio_id)
    items = storage_service.sales_history(portfolio_id)
    for row in items:
        row["provisional"] = bool(cfg and row["currency"] == "rub" and row.get("profit") is not None
                                  and row["warning"] == "Комиссия не подтверждена"
                                  and (not cfg["bonds_only"] or row["type"] == "bond"))
    return {"items": items, "finance": bool(cfg and cfg["sync_enabled"])}


@router.get("/sync/finance")
async def finance(response: Response, portfolio_id: int, current_user: dict = Depends(get_current_user)) -> dict:
    import asyncio
    from app.services.crypto_utils import decrypt_and_maybe_migrate
    from app.services.tbank_finance import load_report

    uid = current_user["sub"]
    _get_portfolio_or_403(portfolio_id, uid)
    cfg = storage_service.get_sync_config(portfolio_id)
    if not cfg or not cfg["sync_enabled"] or not user_can_autosync(uid):
        raise HTTPException(403, "Сверка доступна при активной синхронизации")
    _charge_sync(uid)
    response.headers["Cache-Control"] = "private, no-store"
    try:
        token, _ = decrypt_and_maybe_migrate(cfg["tbank_token_enc"])
        data = await asyncio.wait_for(load_report(TBankService(token), cfg["tbank_account_id"]), 60)
    except Exception:
        raise HTTPException(502, "Не удалось получить полную историю счёта") from None
    _get_portfolio_or_403(portfolio_id, uid)
    if cfg != storage_service.get_sync_config(portfolio_id):
        raise HTTPException(409, "Данные изменились. Повторите сверку")
    return data


@router.get("/sync/redemptions")
async def redemptions(response: Response, portfolio_id: int, current_user: dict = Depends(get_current_user)) -> dict:
    _get_portfolio_or_403(portfolio_id, current_user["sub"])
    response.headers["Cache-Control"] = "private, no-store"
    return {"items": storage_service.redemption_history(portfolio_id)}


@router.get("/sync/coupon-history")
async def coupon_history(
    response: Response,
    portfolio_id: int,
    before: int | None = Query(None, gt=0, le=2**63-1),
    current_user: dict = Depends(get_current_user),
) -> dict:
    _get_portfolio_or_403(portfolio_id, current_user["sub"])
    response.headers["Cache-Control"] = "private, no-store"
    return storage_service.coupon_history(portfolio_id, before)


@router.get("/sync/status")
async def tbank_sync_status(
    portfolio_id: int,
    current_user: dict = Depends(get_current_user),
) -> dict:
    """Return current sync configuration and status for a portfolio."""
    user_id = current_user["sub"]
    _get_portfolio_or_403(portfolio_id, user_id)

    cfg = storage_service.get_sync_config(portfolio_id)
    if not cfg:
        return {"enabled": False}

    pending_removal = parse_pending_removal(cfg.get("last_sync_error"))
    last_error = sync_error_text(cfg["last_sync_error"])
    check = storage_service.coupon_check_status(portfolio_id)
    warning = COUPON_WARNINGS.get(check["status"]) if check else None

    cash: list[dict] = []
    raw_cash = cfg.get("cash_balance")
    if raw_cash:
        try:
            parsed = json.loads(raw_cash)
            if isinstance(parsed, list):
                cash = parsed
        except (ValueError, TypeError):
            pass

    cash_total_rub = 0.0
    for c in cash:
        currency = (c.get("currency") or "").upper()
        amount = float(c.get("amount") or 0)
        if currency in ("RUB", "SUR", ""):
            rate = 1.0
        else:
            rate = await moex_service._get_fx_rate(currency) or 0.0
        amount_rub = round(amount * rate, 2) if rate else 0.0
        c["amount_rub"] = amount_rub
        cash_total_rub += amount_rub
    cash_total_rub = round(cash_total_rub, 2)

    return {
        "enabled": cfg["sync_enabled"],
        "masked_token": cfg["tbank_token_prefix"] + "***",
        "account_id": cfg["tbank_account_id"],
        "bonds_only": cfg["bonds_only"],
        "last_sync_at": cfg["last_sync_at"],
        "coupon_check": check,
        "coupon_warning": warning,
        "last_sync_error": last_error,
        "pending_removal": pending_removal,
        "cash": cash,
        "cash_total_rub": cash_total_rub,
        "cash_updated_at": cfg.get("cash_updated_at"),
    }


@router.get("/sync/pending")
async def tbank_sync_pending(current_user: dict = Depends(get_current_user)) -> dict:
    """Pending removals across the user's sync-enabled portfolios.

    The all-portfolios view has no single portfolio to query, so it asks for
    every reconciliation the user still has to confirm.
    """
    items = []
    for portfolio in storage_service.get_portfolios(current_user["sub"]):
        cfg = storage_service.get_sync_config(portfolio["id"])
        if not cfg or not cfg["sync_enabled"]:
            continue
        tickers = parse_pending_removal(cfg.get("last_sync_error"))
        if tickers:
            items.append({"portfolio_id": portfolio["id"], "name": portfolio["name"], "tickers": tickers})
    return {"items": items}


@router.post("/sync/disable")
async def tbank_sync_disable(
    payload: TBankSyncDisableInput,
    current_user: dict = Depends(get_current_user),
) -> dict:
    """Disable auto-sync for a portfolio."""
    user_id = current_user["sub"]
    _get_portfolio_or_403(payload.portfolio_id, user_id)

    cfg = storage_service.get_sync_config(payload.portfolio_id)
    if not cfg:
        raise HTTPException(status_code=404, detail="Синхронизация не настроена")

    storage_service.set_sync_enabled(payload.portfolio_id, False)
    logger.info("AUDIT tbank_sync_disable: user_id=%d portfolio_id=%d", user_id, payload.portfolio_id)
    return {"ok": True}


@router.post("/sync/now")
async def tbank_sync_now(
    payload: TBankSyncNowInput,
    current_user: dict = Depends(get_current_user),
) -> dict:
    """Trigger an immediate sync for an already-configured portfolio."""
    user_id = current_user["sub"]
    _get_portfolio_or_403(payload.portfolio_id, user_id)

    cfg = storage_service.get_sync_config(payload.portfolio_id)
    if not cfg:
        raise HTTPException(status_code=404, detail="Синхронизация не настроена")
    if not cfg["sync_enabled"]:
        raise HTTPException(status_code=400, detail="Синхронизация отключена")
    if not user_can_autosync(user_id):
        storage_service.set_sync_enabled(payload.portfolio_id, False)
        raise HTTPException(
            status_code=403,
            detail=f"Автосинхронизация бесплатна {FREE_AUTOSYNC_DAYS} дней после регистрации. "
                   "Оформите Pro, чтобы продолжить.",
        )

    _charge_sync(user_id)
    try:
        result = await do_sync_one(payload.portfolio_id, cfg, source="manual")
    except TBankError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc
    except Exception as exc:
        logger.exception("tbank_sync_now failed for portfolio_id=%d", payload.portfolio_id)
        raise HTTPException(status_code=500, detail="Ошибка синхронизации") from exc

    cfg = storage_service.get_sync_config(payload.portfolio_id)
    return {
        "ok": not result.get("sync_error") and not result.get("skipped"),
        "errors": result.get("errors", []),
        "coupon_status": result.get("coupon_status"),
        "coupon_warning": COUPON_WARNINGS.get(result.get("coupon_status")),
        "sync_error": result.get("sync_error"),
        "removed": result.get("removed", 0),
        "last_sync_at": cfg["last_sync_at"] if cfg else None,
        "added": result.get("added", 0),
        "updated": result.get("updated", 0),
        "removed_candidates": result.get("removed_candidates", []),
        "skipped": result.get("skipped", False),
    }


@router.post("/sync/confirm-removal")
async def tbank_sync_confirm_removal(
    payload: TBankConfirmRemovalInput,
    current_user: dict = Depends(get_current_user),
) -> dict:
    """Confirm or reject removal of positions that disappeared from broker."""
    user_id = current_user["sub"]
    _get_portfolio_or_403(payload.portfolio_id, user_id)

    cfg = storage_service.get_sync_config(payload.portfolio_id)
    if not cfg:
        raise HTTPException(status_code=404, detail="Синхронизация не настроена")

    pending = parse_pending_removal(cfg["last_sync_error"])
    selected = set(payload.tickers)
    if not selected or not selected.issubset(pending):
        raise HTTPException(409, "Список для сверки изменился. Обновите портфель")
    items = []
    if payload.confirm:
        items = [i for i in storage_service.get_tbank_items(payload.portfolio_id)
                 if i["ticker"] in selected and (not cfg["bonds_only"] or i["instrument_type"] == "bond")]
        if len(items) != len(selected) or {i["ticker"] for i in items} != selected:
            raise HTTPException(409, "Не удалось однозначно определить позиции")
    remaining = [t for t in pending if t not in selected]
    try:
        removed = storage_service.close_tbank_items(
            cfg, items, resolve=True,
            remaining_error=sync_status_message(sync_error_text(cfg["last_sync_error"]), remaining),
        )
    except ValueError as exc:
        raise HTTPException(409, "Список для сверки изменился. Обновите портфель") from exc
    if removed:
        cache_service.invalidate(payload.portfolio_id)

    logger.info(
        "AUDIT tbank_confirm_removal: user_id=%d portfolio_id=%d confirm=%s removed=%d",
        user_id, payload.portfolio_id, payload.confirm, removed,
    )
    return {"ok": True, "removed": removed}
