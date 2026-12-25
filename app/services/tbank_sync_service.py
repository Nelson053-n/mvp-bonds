"""Background T-Bank portfolio sync service.

Handles decryption, sync execution, status updates, and concurrency guard.
Designed to be broker-agnostic in the future: other brokers can follow
the same pattern (do_sync_one + _XXXX_INTERVAL background loop).
"""

import asyncio
import logging
from datetime import datetime, timezone
from html import escape

from app.services.crypto_utils import decrypt_and_maybe_migrate
from app.services.notification_service import notification_service
from app.services.storage_service import storage_service
from app.services.tbank_service import TBankError, TBankService

logger = logging.getLogger(__name__)

_PENDING_REMOVAL_PREFIX = "PENDING_REMOVAL:"

# TTL for the cross-process sync lock. A sync (GetOperations + writes) should
# finish well within this; if a worker crashes mid-sync, the lock is reclaimed
# after this many seconds so the portfolio isn't stuck.
_SYNC_LOCK_TTL_SECONDS = 600


def sync_status_message(error: str | None, pending: list[str]) -> str | None:
    """Keep failures first so the background retry policy still sees them."""
    if not pending:
        return error
    return (error + "\n" if error else "") + _PENDING_REMOVAL_PREFIX + ",".join(pending)


def sync_error_text(status: str | None) -> str | None:
    if not status or status.startswith(_PENDING_REMOVAL_PREFIX):
        return None
    return status.partition("\n" + _PENDING_REMOVAL_PREFIX)[0]


def parse_pending_removal(last_sync_error: str | None) -> list[str]:
    pending = (last_sync_error or "").rsplit("\n", 1)[-1]
    if not pending.startswith(_PENDING_REMOVAL_PREFIX):
        return []
    return [t.strip() for t in pending[len(_PENDING_REMOVAL_PREFIX):].split(",") if t.strip()]


def _is_auth_error(message: str) -> bool:
    return "токен" in message.lower() or "401" in message


def _prev_error_is_real(portfolio_id: int) -> bool:
    """True, если синк УЖЕ был в ошибке. PENDING_REMOVAL — не сбой, а успешный синк."""
    cfg = storage_service.get_sync_config(portfolio_id) or {}
    prev = cfg.get("last_sync_error")
    return bool(prev) and not prev.startswith(_PENDING_REMOVAL_PREFIX)


async def _notify_sync_failed(portfolio_id: int, auth_error: bool) -> str:
    """Одно Telegram-сообщение владельцу при переходе «ок → ошибка».

    Вызывающий отвечает за проверку перехода. Любой сбой здесь только логируется:
    уведомление не должно ломать сам синк. Ретраи и отписку по 403/400 делает
    notification_service.send_telegram.
    """
    try:
        token = storage_service.get_setting("tg_bot_token", "")
        portfolio = storage_service.get_portfolio(portfolio_id)
        owner = storage_service.get_user_by_id(portfolio["user_id"]) if portfolio else None
        chat_id = (owner or {}).get("tg_chat_id")
        if not token or not chat_id:
            return "unconfigured"
        name = escape(str(portfolio.get("name") or ""))
        if auth_error:
            text = (
                f"⚠️ Синхронизация портфеля «{name}» с Т-Банком не удалась: "
                "токен недействителен. Автосинхронизация отключена — "
                "обновите токен в настройках портфеля."
            )
        else:
            text = (
                f"⚠️ Синхронизация портфеля «{name}» с Т-Банком не удалась: "
                "Т-Банк временно недоступен. Приложение повторит попытку само."
            )
        sent = await notification_service.send_telegram(token, str(chat_id), text)
        return "sync_sent" if sent else "failed"
    except Exception:
        logger.exception("sync_portfolio %d: не удалось отправить уведомление об ошибке", portfolio_id)
        return "failed"


COUPON_WARNINGS = {
    "duplicate": "Т-Банк повторил операцию выплаты купона",
    "possible_duplicate": "Возможный дубль купона. Проверьте выплаты в Т-Банке",
    "conflict": "Данные ранее учтённого купона изменились в Т-Банке",
    "mismatch": "Журнал купонов расходится с операциями Т-Банка",
    "projection": "Сумма купонов в портфеле расходится с журналом",
    "unavailable": "Не удалось завершить сверку купонов с Т-Банком",
}


async def _check_coupons(pid, account, result, now, counts=None):
    check = result.pop("_coupon_check", None)
    try:
        status, notify = storage_service.reconcile_coupons(pid, account, check, now, counts)
    except Exception:
        logger.warning("Coupon reconciliation unavailable for portfolio_id=%d", pid)
        status, notify = "unavailable", False
    result["coupon_status"] = status
    if not notify:
        return "none" if status in ("ok", "unavailable") else "suppressed"
    try:
        portfolio = storage_service.get_portfolio(pid)
        owner = storage_service.get_user_by_id(portfolio["user_id"]) if portfolio else None
        chat = (owner or {}).get("tg_chat_id")
        token = storage_service.get_setting("tg_bot_token", "") if chat else None
        if token:
            name = escape(str(portfolio.get("name") or ""))
            text = f"⚠️ BondAI · «{name}» — {COUPON_WARNINGS[status]}."
            if await notification_service.send_telegram(token, str(chat), text):
                try:
                    storage_service.mark_coupon_check_sent(pid, account, now)
                except Exception:
                    logger.exception("Failed to mark coupon alert for portfolio_id=%d", pid)
                return "sent"
            return "failed"
        return "unconfigured"
    except Exception:
        logger.warning("Coupon notification failed for portfolio_id=%d", pid)
        return "failed"


_slots = asyncio.Semaphore(2)
_active_owners: set[int] = set()
_active_accounts: set[str] = set()


async def do_sync_one(portfolio_id: int, cfg: dict, *, source: str) -> dict:
    owner = cfg.get("user_id")
    if owner is None:
        portfolio = storage_service.get_portfolio(portfolio_id)
        owner = portfolio["user_id"] if portfolio else None
    account = cfg["tbank_account_id"]
    if _slots.locked() or owner in _active_owners or account in _active_accounts:
        return {"skipped": True, "added": 0, "updated": 0, "removed_candidates": [], "errors": []}
    if source not in ("auto", "manual"):
        raise ValueError("Invalid T-Bank sync source")
    async with _slots:
        _active_owners.add(owner)
        _active_accounts.add(account)
        try:
            return await _sync_locked(portfolio_id, cfg, source=source)
        finally:
            _active_owners.discard(owner)
            _active_accounts.discard(account)


async def _sync_locked(portfolio_id: int, cfg: dict, *, source: str) -> dict:
    """Decrypt token, run sync, update status in DB.

    Returns result dict with keys: added, updated, removed_candidates, errors.
    Also sets {"skipped": True} if another sync for this portfolio is already running.
    """
    now_ts = int(datetime.now(timezone.utc).timestamp())
    if not storage_service.acquire_sync_lock(portfolio_id, now_ts, _SYNC_LOCK_TTL_SECONDS):
        logger.debug("sync_portfolio %d: already in progress, skipping", portfolio_id)
        return {"skipped": True, "added": 0, "updated": 0, "removed_candidates": [], "errors": []}

    counts = {}
    status, sync_status, notification = "unavailable", "error", "none"
    try:
        token, migrated_enc = decrypt_and_maybe_migrate(cfg["tbank_token_enc"])
        if migrated_enc is not None:
            # Token was stored under the legacy jwt_secret-derived key; persist
            # it re-encrypted under the dedicated key (lazy migration).
            storage_service.update_sync_token(portfolio_id, migrated_enc)
            logger.info("AUDIT tbank_token re-encrypted portfolio=%d", portfolio_id)
        svc = TBankService(token)
        result = await svc.sync_portfolio(
            portfolio_id=portfolio_id,
            account_id=cfg["tbank_account_id"],
            bonds_only=cfg["bonds_only"],
            storage=storage_service,
            source=source,
        )

        now_iso = datetime.now(timezone.utc).isoformat()

        notification = await _check_coupons(portfolio_id, cfg["tbank_account_id"], result, now_iso, counts)
        status = result["coupon_status"]
        error = None
        if result.get("errors"):
            error = "Синхронизация не завершена. Проверьте " + ", ".join(result["errors"])
            result["sync_error"] = error
        storage_service.update_sync_status(
            portfolio_id, now_iso, sync_status_message(error, result["removed_candidates"]),
        )

        sync_status = "partial" if error else "ok"
        return result

    except TBankError as exc:
        now_iso = datetime.now(timezone.utc).isoformat()
        error_msg = exc.message[:500]
        was_failing = _prev_error_is_real(portfolio_id)
        storage_service.update_sync_status(portfolio_id, now_iso, error_msg)
        # Disable sync on auth failure to avoid repeated 401s
        auth_error = _is_auth_error(exc.message)
        if auth_error:
            storage_service.set_sync_enabled(portfolio_id, False)
            logger.warning(
                "sync_portfolio %d: auth error, sync disabled: %s", portfolio_id, exc.message
            )
        notification = "suppressed"
        if not was_failing:
            notification = await _notify_sync_failed(portfolio_id, auth_error)
        raise
    except Exception as exc:
        now_iso = datetime.now(timezone.utc).isoformat()
        was_failing = _prev_error_is_real(portfolio_id)
        storage_service.update_sync_status(portfolio_id, now_iso, str(exc)[:500])
        notification = "suppressed"
        if not was_failing:
            notification = await _notify_sync_failed(portfolio_id, False)
        raise
    finally:
        try:
            logger.info("AUDIT coupon_check: portfolio_id=%d source=%s sync_status=%s status=%s notification=%s",
                        portfolio_id, source, sync_status, status, notification)
            storage_service.save_coupon_history(
                portfolio_id, datetime.now(timezone.utc).isoformat(), status, sync_status, counts, notification,
                source=source,
            )
        except Exception:
            logger.exception("Cannot save coupon history for portfolio_id=%d", portfolio_id)
        finally:
            storage_service.release_sync_lock(portfolio_id)
