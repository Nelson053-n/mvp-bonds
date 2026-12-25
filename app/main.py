from contextlib import asynccontextmanager
import asyncio
import html
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

# Файлы, которые создаёт сервис (база, бэкапы, lock), — только владельцу.
# Сервер общий с другими проектами; с umask 022 новые бэкапы базы получали
# права 644 и читались любым пользователем (аудит 12.10.2026, H2). Ставим до
# импорта сервисов: storage_service открывает базу при импорте.
os.umask(0o077)

from fastapi import FastAPI, Depends, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from app.api.auth import router as auth_router
from app.api.accounting import router as accounting_router
from app.api.bond_pages import _BASE_URL as PUBLIC_SITE, error_page_html, router as bond_pages_router
from app.api.public_bonds import router as public_bonds_router
from app.api.bonds import router as bonds_router
from app.api.calculators import router as calculators_router
from app.api.legal_pages import router as legal_pages_router
from app.api.uchebnik_page import router as uchebnik_router
from app.api.uchebnik_articles import router as uchebnik_articles_router
from app.api.uchebnik_articles import _LINKS as _UCHEBNIK_LINKS
from app.api.uchebnik_articles_more import SLUGS as _UCHEBNIK_MORE_SLUGS
from app.api.uchebnik_articles_more import router as uchebnik_articles_more_router
from app.api import ofz_pages as _ofz_pages
from app.api.pdf import router as pdf_router
from app.api.portfolio import router as portfolio_router
from app.api.portfolios import router as portfolios_router
from app.api.settings import router as settings_router
from app.api.admin import router as admin_router
from app.api.admin_mail import router as admin_mail_router
from app.api.tbank import router as tbank_router
from app.api.waitlist import router as waitlist_router
from app.api.billing import payment_review_loop, router as billing_router
from app.api.support import router as support_router
from app.api.watchlist import router as watchlist_router
from app.api.deps import get_shared_portfolio
from app.config import settings
from app.services.cache_service import cache_service
from app.services.storage_service import storage_service
from app.services.portfolio_service import portfolio_service
from app.services.rating_utils import rating_worsened
from app.logging_config import setup_logging
from app.exceptions import ValidationError as PortfolioValidationError


setup_logging()
logger = logging.getLogger(__name__)

_ui_dir = Path(__file__).parent / "ui"
_static_dir = _ui_dir / "static"
dashboard_path = _ui_dir / "dashboard.html"
landing_path = _ui_dir / "landing.html"

_NO_CACHE_HEADERS = {
    "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
    "Pragma": "no-cache",
    "Expires": "0",
}

_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "X-XSS-Protection": "1; mode=block",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "geolocation=(), microphone=(), camera=()",
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
    "Content-Security-Policy": (
        "default-src 'self'; object-src 'none'; base-uri 'none'; "
        "form-action 'self' https://test.bondai.ru https://bondai.ru; "
        "script-src 'self' 'unsafe-inline' https://mc.yandex.ru https://mc.yandex.com; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; "
        # Yandex.Metrika audience-sync pixels load from yandex.ru/an
        "img-src 'self' data: https://mc.yandex.ru https://mc.yandex.com https://yandex.ru; "
        # Webvisor uses a websocket (wss) to mc.yandex.ru
        "connect-src 'self' https://mc.yandex.ru https://mc.yandex.com wss://mc.yandex.ru; "
        # Metrika opens an iframe on mc.yandex.ru for session replay
        "frame-src https://mc.yandex.ru; "
        "frame-ancestors 'none';"
    ),
}

# ── Static file serving config ──────────────────────────────────────────────
# Maps URL path → (filename, media_type, cache_header).
# Binary files use read_bytes(); text files use read_text().

_STATIC_CACHE = "public, max-age=86400"
_NO_CACHE = "no-cache, no-store"

_STATIC_FILES: dict[str, tuple[str, str, str]] = {
    "/manifest.json":       ("manifest.json",       "application/manifest+json", _STATIC_CACHE),
    "/og-image.png":        ("og-image.png",        "image/png",                 _STATIC_CACHE),
    "/icon-192.png":        ("icon-192.png",        "image/png",                 _STATIC_CACHE),
    "/icon-512.png":        ("icon-512.png",        "image/png",                 _STATIC_CACHE),
    "/favicon-32.png":      ("favicon-32.png",      "image/png",                 _STATIC_CACHE),
    "/favicon.ico":         ("favicon-32.png",      "image/png",                 _STATIC_CACHE),
    "/apple-touch-icon.png":("apple-touch-icon.png","image/png",                 _STATIC_CACHE),
    "/sw.js":               ("sw.js",               "application/javascript",    _NO_CACHE),
}

_TEXT_TYPES = {"application/manifest+json", "application/javascript"}


def _register_static_routes(application: FastAPI) -> None:
    """Register all static file routes from _STATIC_FILES config."""
    for url_path, (filename, media_type, cache) in _STATIC_FILES.items():
        file_path = _ui_dir / filename

        def _make_handler(fp: Path = file_path, mt: str = media_type, ch: str = cache):
            async def handler():
                content = fp.read_text(encoding="utf-8") if mt in _TEXT_TYPES else fp.read_bytes()
                return Response(content, media_type=mt, headers={"Cache-Control": ch})
            return handler

        application.api_route(url_path, methods=["GET", "HEAD"])(_make_handler())


# ── Background tasks ────────────────────────────────────────────────────────

# After this many consecutive failures of a critical task (backup / daily
# snapshot), send a Telegram alert so the operator notices a silently broken
# loop instead of discovering missing backups days later.
_FAILURE_ALERT_THRESHOLD = 3

# Кэш считается зависшим, если не обновлялся дольше N интервалов обновления.
_CACHE_STALE_FACTOR = 3


async def _alert_task_failure(task_name: str, streak: int, exc: Exception) -> None:
    """Best-effort Telegram alert that a critical background task keeps failing.

    No-op when TG isn't configured. Never raises — an alert failure must not
    take down the loop that called it.
    """
    try:
        from app.services.notification_service import notification_service
        s = storage_service.get_all_settings()
        tg_token = s.get("tg_bot_token", "")
        tg_chat_id = s.get("tg_chat_id", "")
        if not tg_token or not tg_chat_id:
            return
        msg = (
            f"\U0001f6a8 <b>Фоновая задача не работает</b>\n\n"
            f"Задача: <b>{task_name}</b>\n"
            f"Сбоев подряд: {streak}\n"
            f"Последняя ошибка: {type(exc).__name__}: {exc}"
        )
        await notification_service.send_telegram(tg_token, tg_chat_id, msg)
    except Exception:
        logger.exception("Failed to send background-task failure alert (%s)", task_name)


async def _cleanup_shares_loop():
    while True:
        await asyncio.sleep(3600)
        try:
            storage_service.cleanup_expired_shares()
        except Exception:
            logger.exception("cleanup_shares_loop: iteration failed")


async def _indexnow_loop():
    """Submit all public URLs to IndexNow (Yandex/Bing) once a day.

    Waits a short delay after startup so the bonds cache is warm, then resubmits
    daily. Best-effort: never raises.
    """
    from app.services import indexnow_service
    from app.api.bond_pages import all_public_urls
    await asyncio.sleep(120)  # let the per-process bonds cache warm first
    while True:
        try:
            urls = await all_public_urls()
            if urls:
                await indexnow_service.submit(urls)
        except Exception:
            logger.warning("IndexNow loop iteration failed", exc_info=True)
        await asyncio.sleep(24 * 3600)


async def _snapshot_loop():
    """Save daily portfolio snapshots for all portfolios."""
    from datetime import datetime, timezone
    fail_streak = 0
    while True:
        now = datetime.now(timezone.utc)
        seconds_until_midnight = (24*3600) - (now.hour*3600 + now.minute*60 + now.second) + 300
        await asyncio.sleep(seconds_until_midnight % (24*3600) or 24*3600)
        try:
            portfolios_list = storage_service.get_all_portfolios_raw()
            for p in portfolios_list:
                try:
                    rows = await portfolio_service.get_table(p["id"])
                    securities_value = sum(r.current_value or 0 for r in rows)
                    total_cost = sum((r.purchase_price or 0) * (r.quantity or 0) for r in rows)
                    cash_rub = await portfolio_service.get_cash_rub(p["id"])
                    # Portfolio value = securities + cash (selling into cash mustn't drop it)
                    storage_service.save_portfolio_snapshot(
                        p["id"], securities_value + cash_rub, total_cost, securities_value
                    )
                except Exception:
                    logger.exception("snapshot_loop: failed for portfolio_id=%s", p.get("id"))
            fail_streak = 0
        except Exception as exc:
            fail_streak += 1
            logger.exception("snapshot_loop: iteration failed (streak=%d)", fail_streak)
            if fail_streak >= _FAILURE_ALERT_THRESHOLD:
                await _alert_task_failure("Ежедневные снапшоты портфелей", fail_streak, exc)


async def _notification_loop():
    """Check and send coupon notifications every 6 hours."""
    from app.services.notification_service import notification_service
    while True:
        await asyncio.sleep(3600 * 6)
        try:
            await notification_service.check_and_send_coupon_notifications()
        except Exception:
            logger.exception("notification_loop: coupon check failed")


async def _price_alert_loop():
    """Check price alerts right after each cache refresh.

    check_price_alerts() existed but was never scheduled: users could create
    an alert (UI + endpoints + Pro limits all worked) and no notification
    would ever be sent. Tied to the cache interval so alerts fire against
    freshly refreshed MOEX prices rather than on a timer of their own.
    """
    from app.services.cache_service import cache_service
    from app.services.notification_service import notification_service

    while True:
        await asyncio.sleep(cache_service.refresh_interval)
        try:
            await notification_service.check_price_alerts()
        except Exception:
            logger.exception("price_alert_loop: price alert check failed")


# Портфель, чей последний синк упал (например, 504 на стороне Т-Банка, таймаут 30 с),
# пробуем не каждый цикл, а раз в _TBANK_FAILED_RETRY_EVERY циклов.
_TBANK_FAILED_RETRY_EVERY = 3


async def _tbank_sync_cycle(skipped: dict[int, int]) -> None:
    """Один проход синка. skipped: portfolio_id -> сколько циклов подряд пропущен (в памяти)."""
    from app.services.tbank_sync_service import _PENDING_REMOVAL_PREFIX, do_sync_one
    from app.api.deps import user_can_autosync
    syncs = storage_service.get_all_enabled_syncs()
    active_ids = {cfg["portfolio_id"] for cfg in syncs}
    for pid in [p for p in skipped if p not in active_ids]:
        del skipped[pid]
    for cfg in syncs:
        pid = cfg["portfolio_id"]
        try:
            # Free trial expired (non-Pro past the window) → disable sync.
            if not user_can_autosync(cfg["user_id"]):
                storage_service.set_sync_enabled(pid, False)
                logger.info("Auto-sync disabled (free trial ended): portfolio_id=%d user_id=%d",
                            pid, cfg["user_id"])
                continue
            # PENDING_REMOVAL — не сбой синка (синк прошёл), такие не притормаживаем.
            last_error = cfg.get("last_sync_error")
            if last_error and not last_error.startswith(_PENDING_REMOVAL_PREFIX):
                if skipped.get(pid, 0) < _TBANK_FAILED_RETRY_EVERY - 1:
                    skipped[pid] = skipped.get(pid, 0) + 1
                    logger.debug("tbank_sync_loop: portfolio_id=%d skipped after failed sync (%d)",
                                 pid, skipped[pid])
                    continue
                skipped[pid] = 0
            else:
                skipped.pop(pid, None)
            await do_sync_one(pid, cfg, source="auto")
        except Exception:
            logger.exception("tbank_sync_loop: sync failed for portfolio_id=%s", pid)


async def _tbank_sync_loop():
    """Sync all enabled T-Bank portfolios every 10 minutes."""
    SYNC_INTERVAL = 600
    skipped: dict[int, int] = {}
    fail_streak = 0
    await asyncio.sleep(SYNC_INTERVAL)  # first run 10 min after startup
    while True:
        try:
            await _tbank_sync_cycle(skipped)
            fail_streak = 0
        except Exception as exc:
            # Сюда попадает только сбой ВСЕГО прохода (например, не прочиталась БД);
            # падение отдельного портфеля ловится внутри _tbank_sync_cycle и не считается.
            fail_streak += 1
            logger.exception("tbank_sync_loop: unexpected error (streak=%d)", fail_streak)
            if fail_streak >= _FAILURE_ALERT_THRESHOLD:
                await _alert_task_failure("Синк Т-Банка", fail_streak, exc)
        await asyncio.sleep(SYNC_INTERVAL)


def _cache_age_s() -> float | None:
    """Возраст самого свежего обновления кэша котировок в этом воркере, секунды.

    None — ни один портфель ещё не прогрет. Берём самый свежий: если даже он
    устарел, фоновое обновление стоит.
    """
    from app.services.cache_service import cache_service
    stamps = [c.last_refresh for c in cache_service._caches.values() if c.last_refresh > 0]
    return max(0.0, time.time() - max(stamps)) if stamps else None


async def _cache_watchdog_loop():
    """Алерт, если фоновое обновление кэша перестало обновлять данные.

    Сам цикл в cache_service ловит ошибки по каждому портфелю и не падает, поэтому
    fail_streak там не сработал бы никогда; признак поломки — устаревший кэш.
    """
    from app.services.cache_service import cache_service
    fail_streak = 0
    while True:
        await asyncio.sleep(cache_service.refresh_interval)
        age = _cache_age_s()
        if age is not None and age > cache_service.refresh_interval * _CACHE_STALE_FACTOR:
            fail_streak += 1
            logger.error("cache_watchdog: cache stale %.0fs (streak=%d)", age, fail_streak)
            if fail_streak >= _FAILURE_ALERT_THRESHOLD:
                await _alert_task_failure(
                    "Обновление кэша котировок", fail_streak,
                    RuntimeError(f"кэш не обновлялся {age:.0f} с"),
                )
        else:
            fail_streak = 0


async def _rating_refresh_loop():
    """Refresh credit ratings for all portfolio tickers daily at 03:00 UTC."""
    from datetime import datetime, timezone
    from app.services.moex_service import moex_service
    from app.services.notification_service import notification_service

    while True:
        now = datetime.now(timezone.utc)
        secs_to_3am = ((3 - now.hour) % 24) * 3600 - now.minute * 60 - now.second
        if secs_to_3am <= 0:
            secs_to_3am += 86400
        await asyncio.sleep(secs_to_3am)
        try:
            items = storage_service.get_all_portfolio_items_for_rating()
            # Лимит на SmartLab живёт внутри _get_smartlab_credit_rating, но
            # запрос description.json к MOEX там не ограничен: gather по всем
            # тикерам выстреливал 777 запросов разом при пуле 160, и на вялом
            # MOEX (03.09.2026) все 777 упёрлись в pool timeout за 16 секунд.
            # Семафор здесь не тормозит SmartLab (его пропускная способность —
            # интервал 0.25с, а не число задач), но растягивает MOEX-запросы
            # на те же ~3 минуты, что и так занимает цикл.
            sem = asyncio.Semaphore(8)
            s = storage_service.get_all_settings()
            tg_token = s.get("tg_bot_token", "")

            async def _refresh_one(item):
                ticker = item["ticker"]
                try:
                    async with sem:
                        result = await moex_service.refresh_rating_with_sources(ticker)
                except Exception as exc:
                    logger.warning("Rating refresh failed for %s: %s", ticker, exc)
                    return

                sl_rating = result["smartlab"]
                best_rating = result["best"]

                if sl_rating is not None:
                    # Alert only when the rating actually changed today — the history
                    # is deduplicated, so a stale downgrade would otherwise re-alert daily.
                    changed = storage_service.save_rating_history(ticker, sl_rating, "smartlab")

                    history = storage_service.get_recent_rating_history(ticker, "smartlab", limit=3)
                    if (
                        changed
                        and len(history) >= 3
                        and rating_worsened(history[2], history[1])
                        and rating_worsened(history[1], history[0])
                        and tg_token
                    ):
                        # Deliver per user: each holder with a TG chat configured
                        # gets an alert listing only their own portfolios.
                        by_user: dict = {}
                        for h in storage_service.get_portfolios_containing_ticker(ticker):
                            if not h["tg_chat_id"]:
                                continue
                            by_user.setdefault(
                                (h["user_id"], h["tg_chat_id"]), []
                            ).append((h["portfolio"], h["quantity"]))
                        if by_user:
                            try:
                                if item["instrument_type"] == "stock":
                                    snap = await moex_service.get_stock_snapshot(ticker)
                                else:
                                    snap = await moex_service.get_bond_snapshot(ticker)
                                display_name = f"{snap.name} ({ticker})"
                            except Exception:
                                display_name = ticker
                            # parse_mode=HTML: имена портфелей задаёт пользователь.
                            display_name = html.escape(display_name)

                            for (_, chat_id), holdings in by_user.items():
                                label = "Портфель" if len(holdings) == 1 else "Портфели"
                                holdings_line = ", ".join(
                                    f"{html.escape(name)} — {int(qty) if qty == int(qty) else qty} шт."
                                    for name, qty in holdings
                                )
                                msg = (
                                    f"\U0001f534 <b>Двойное ухудшение рейтинга</b>\n\n"
                                    f"Бумага: <b>{display_name}</b>\n"
                                    f"{label}: {holdings_line}\n"
                                    f"SmartLab: {history[2]} \u2192 {history[1]} \u2192 {history[0]}\n"
                                    f"Рейтинг последовательно снижался дважды — возможный риск!"
                                )
                                await notification_service.send_telegram(tg_token, chat_id, msg)
                            logger.warning(
                                "Double downgrade alert for %s sent to %d user(s)", ticker, len(by_user)
                            )

                if best_rating is not None:
                    storage_service.update_rating_all_items_for_ticker(ticker, best_rating)

            await asyncio.gather(*(_refresh_one(i) for i in items))
            logger.info("Daily rating refresh: %d tickers processed", len(items))
        except Exception:
            logger.exception("Daily rating refresh failed")


async def _benchmark_snapshot_loop():
    """Persist RGBI snapshot daily at 23:00 UTC. On startup, backfill last year."""
    from datetime import datetime, timezone, date
    from app.services.moex_service import moex_service

    # On startup: backfill if we have fewer than 100 RGBI points
    try:
        existing = storage_service.get_benchmark_snapshots("RGBI", days=400)
        if len(existing) < 100:
            history = await moex_service.get_index_history("RGBI", days=400)
            if history:
                storage_service.bulk_upsert_benchmark_snapshots("RGBI", history)
                logger.info("RGBI backfill: %d points", len(history))
    except Exception:
        logger.exception("RGBI backfill failed")

    while True:
        now = datetime.now(timezone.utc)
        secs_to_23 = ((23 - now.hour) % 24) * 3600 - now.minute * 60 - now.second
        if secs_to_23 <= 0:
            secs_to_23 += 86400
        await asyncio.sleep(secs_to_23)
        try:
            value = await moex_service.get_index_value("RGBI")
            if value is not None:
                storage_service.upsert_benchmark_snapshot("RGBI", date.today().isoformat(), value)
                logger.info("RGBI snapshot saved: %.2f", value)
        except Exception:
            logger.exception("RGBI snapshot failed")


async def _daily_backup_loop():
    """Create a daily automatic backup at the configured hour (UTC)."""
    from datetime import datetime, timezone
    fail_streak = 0
    while True:
        try:
            hour = int(storage_service.get_setting("backup_daily_hour", "2"))
        except ValueError:
            hour = 2
        now = datetime.now(timezone.utc)
        secs_to_hour = ((hour - now.hour) % 24) * 3600 - now.minute * 60 - now.second
        if secs_to_hour <= 0:
            secs_to_hour += 86400
        await asyncio.sleep(secs_to_hour)
        try:
            storage_service.create_backup(label="auto")
            logger.info("Daily auto backup completed")
            fail_streak = 0
        except Exception as exc:
            fail_streak += 1
            logger.exception("Daily auto backup failed (streak=%d)", fail_streak)
            if fail_streak >= _FAILURE_ALERT_THRESHOLD:
                await _alert_task_failure("Ежедневный бэкап БД", fail_streak, exc)


def _backup_db_on_startup() -> None:
    """Create a rolling backup of the SQLite database on startup. Keeps 3 most recent.

    Startup backups are tagged with a `_startup` suffix and rotated independently
    from the daily `_auto` / manual backups, so frequent restarts can never evict
    the longer-lived daily history.
    """
    import shutil
    from datetime import datetime, timezone

    db_path = Path(storage_service.db_path)
    if not db_path.exists() or db_path.stat().st_size == 0:
        return
    backup_dir = db_path.parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    dst = backup_dir / f"portfolio_{stamp}_startup.db"
    try:
        shutil.copy2(db_path, dst)
        logger.info("DB backup created: %s", dst)
        # Rotate ONLY startup backups (keep 3); never touch _auto/_manual ones.
        backups = sorted(backup_dir.glob("portfolio_*_startup.db"))
        for old in backups[:-3]:
            old.unlink()
            logger.info("Old startup backup removed: %s", old)
    except Exception:
        logger.exception("Failed to create DB backup")


# ── Application ─────────────────────────────────────────────────────────────

def _proc_cmdline(pid: int) -> str | None:
    """Return /proc/<pid>/cmdline as a string, or None if unavailable (non-Linux,
    no permission, or process gone)."""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return f.read().replace(b"\x00", b" ").decode("utf-8", "replace")
    except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
        return None


# Marker identifying our own server process — used to detect PID reuse: a live PID
# whose cmdline doesn't look like ours is a recycled PID, not the old leader.
_LEADER_MARKER = "uvicorn"


def _acquire_leader_lock() -> bool:
    """Try to become the single 'leader' worker for DB-writing background tasks.

    With uvicorn --workers N, the lifespan runs in every worker. Tasks that write
    to the shared SQLite DB (snapshots, notifications, backups, …) must run in
    exactly one worker. We elect a leader via an atomic O_CREAT|O_EXCL lock file;
    a stale file from a crashed leader is reclaimed when its PID is dead OR the
    PID is alive but has been recycled by an unrelated process (verified via
    /proc/<pid>/cmdline, so a reused PID can't permanently block leadership).
    """
    lock_path = Path(storage_service.db_path).parent / ".leader.lock"

    def _try_create() -> bool:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            os.write(fd, f"{os.getpid()}:{_LEADER_MARKER}".encode())
            os.close(fd)
            return True
        except FileExistsError:
            return False

    if _try_create():
        return True

    # Lock exists — decide whether the holder is genuinely still alive.
    def _holder_alive() -> bool:
        try:
            raw = lock_path.read_text().strip()
        except FileNotFoundError:
            return False  # vanished — treat as free
        pid_str = raw.split(":", 1)[0]
        try:
            holder = int(pid_str)
        except ValueError:
            return False  # malformed lock → reclaimable
        try:
            os.kill(holder, 0)  # raises if PID not alive
        except (ProcessLookupError, ValueError):
            return False  # dead PID
        except PermissionError:
            # PID alive but owned by another user → almost certainly recycled,
            # not our worker. Confirm via cmdline when possible.
            cmd = _proc_cmdline(holder)
            return cmd is not None and _LEADER_MARKER in cmd
        # PID alive and signalable. Guard against PID reuse: if we can read the
        # cmdline and it isn't one of ours, the PID was recycled → reclaim.
        cmd = _proc_cmdline(holder)
        if cmd is not None and _LEADER_MARKER not in cmd and "python" not in cmd:
            return False
        return True

    if _holder_alive():
        return False  # genuine leader present → we are a follower
    # Stale or recycled — reclaim.
    try:
        lock_path.unlink()
    except FileNotFoundError:
        pass
    return _try_create()


def _release_leader_lock() -> None:
    """Remove the lock on graceful shutdown — but only if it still holds OUR pid,
    so we never delete a lock another worker may have legitimately taken over."""
    lock_path = Path(storage_service.db_path).parent / ".leader.lock"
    try:
        raw = lock_path.read_text().strip()
    except FileNotFoundError:
        return
    if raw.split(":", 1)[0] == str(os.getpid()):
        try:
            lock_path.unlink()
        except FileNotFoundError:
            pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Starting up application")
    # Per-process cache warms in EVERY worker (it serves that worker's requests).
    cache_service.start_background()

    is_leader = _acquire_leader_lock()
    if is_leader:
        logger.info("This worker is the background-task leader (pid=%s)", os.getpid())
        _backup_db_on_startup()
        asyncio.create_task(_cleanup_shares_loop())
        asyncio.create_task(_snapshot_loop())
        asyncio.create_task(_notification_loop())
        asyncio.create_task(_price_alert_loop())
        asyncio.create_task(_rating_refresh_loop())
        asyncio.create_task(_tbank_sync_loop())
        asyncio.create_task(_cache_watchdog_loop())
        asyncio.create_task(_daily_backup_loop())
        asyncio.create_task(_benchmark_snapshot_loop())
        from app.services.ofz_warm import ofz_warm_loop
        asyncio.create_task(ofz_warm_loop())
        from app.services.mail_client import mail_sync_loop
        asyncio.create_task(mail_sync_loop())
        asyncio.create_task(payment_review_loop())
        from app.services import telegram_net
        asyncio.create_task(telegram_net.watch_routes())
        # Public Telegram bond-search bot — only in the leader so a single
        # getUpdates poller exists per token (avoids 409 conflicts). No-op if
        # MVP_TG_BOT_TOKEN is unset.
        from app.services.telegram_bot_service import telegram_bot_service
        if telegram_bot_service.enabled:
            logger.info("Starting Telegram bond-search bot")
            asyncio.create_task(telegram_bot_service.run_polling())
        # IndexNow: daily-resubmit all public URLs to Yandex/Bing so new bond
        # pages index within minutes. Leader-only (one submit per deploy). No-op
        # if MVP_INDEXNOW_KEY is unset.
        from app.services import indexnow_service
        if indexnow_service.enabled():
            logger.info("IndexNow enabled — scheduling daily URL submission")
            asyncio.create_task(_indexnow_loop())
    else:
        logger.info("This worker is a follower — DB-writing background tasks skipped")
    yield
    logger.info("Shutting down application")
    cache_service.stop_background()
    if is_leader:
        try:
            from app.services.telegram_bot_service import telegram_bot_service
            telegram_bot_service.stop()
        except Exception:
            logger.exception("Failed to stop Telegram bond-search bot on shutdown")
        _release_leader_lock()
    # Общие HTTP-клиенты живут весь процесс — закрываем явно, иначе
    # при graceful-reload (SIGHUP) остаются висеть открытые соединения.
    try:
        from app.services.moex_service import moex_service
        from app.services.tbank_service import aclose_client as tbank_aclose
        await moex_service.aclose()
        await tbank_aclose()
    except Exception:
        logger.exception("Failed to close HTTP clients on shutdown")
    try:
        storage_service.checkpoint()
        logger.info("WAL checkpoint completed")
    except Exception:
        logger.exception("WAL checkpoint failed")


app = FastAPI(
    title="MVP LLM Portfolio",
    version="0.1.0",
    lifespan=lifespan,
)


# ── Exception handlers ──────────────────────────────────────────────────────

_API_PREFIXES = (
    "/auth/", "/bonds/", "/portfolios/", "/pdf/",
    "/settings/", "/admin/", "/watchlist/", "/tbank/",
    "/health", "/api-info",
)


# Поля форм входа/регистрации/профиля → понятное сообщение. Стандартный 422
# отдаёт detail списком, а фронт выводит String(detail) — пользователь видел
# «[object Object]» после того, как у username появился белый список символов.
_AUTH_FIELD_MESSAGES = {
    "username": "Имя: 3–32 символа — буквы, цифры и _ . @ + -",
    "new_username": "Имя: 3–32 символа — буквы, цифры и _ . @ + -",
    "password": "Пароль — не короче 6 символов",
    "new_password": "Пароль — не короче 6 символов",
    "email": "Неверный формат email",
    "tg_chat_id": "Неверный Telegram ID",
}


@app.exception_handler(RequestValidationError)
async def auth_validation_handler(request: Request, exc: RequestValidationError):
    if not request.url.path.startswith("/auth/"):
        return await request_validation_exception_handler(request, exc)
    fields = [str(e.get("loc", ())[-1]) for e in exc.errors() if e.get("loc")]
    msgs = list(dict.fromkeys(_AUTH_FIELD_MESSAGES.get(f, "Проверьте введённые данные") for f in fields))
    return JSONResponse(status_code=422, content={"detail": "; ".join(msgs) or "Проверьте введённые данные"})


@app.exception_handler(404)
async def not_found_handler(request: Request, exc):
    """Return HTML 404 for browser requests, JSON 404 for API requests."""
    if request.url.path.startswith(_API_PREFIXES):
        return JSONResponse(status_code=404, content={"detail": getattr(exc, "detail", "Not found")})
    html = error_page_html(
        "\U0001f50d", "Страница не найдена",
        "Запрашиваемая страница не существует или была перемещена.",
        title="Страница не найдена — Bond AI",
    )
    return HTMLResponse(html, status_code=404, headers={"Cache-Control": "no-store"})


@app.exception_handler(Exception)
async def generic_exception_handler(request: Request, exc: Exception):
    logger.error("Unhandled exception: %s %s — %s", request.method, request.url.path, exc, exc_info=exc)
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})


@app.exception_handler(PortfolioValidationError)
async def portfolio_validation_handler(request: Request, exc: PortfolioValidationError):
    return JSONResponse(status_code=409, content={'detail': exc.detail})


# ── Middleware ───────────────────────────────────────────────────────────────

@app.middleware("http")
async def add_security_headers(request: Request, call_next) -> Response:
    response = await call_next(request)
    for header, value in _SECURITY_HEADERS.items():
        response.headers[header] = value
    # Only permit the three audited inline blocks from dashboard.html.
    # Keep legacy attribute handlers separate until they are migrated.
    if (request.url.path in _PRIVATE_HTML_PAGES or request.scope.get('endpoint') is view_shared_portfolio) and response.status_code == 200:
        response.headers['Content-Security-Policy'] += (
            " script-src-elem 'self' https://mc.yandex.ru https://mc.yandex.com "
            "'sha256-XAEUX7Dohx5e30PwmQJBqUAS2H+/5vnBHMdpBTjmcO4=' 'sha256-ehPVrgdV2GwJCE7DAMSg8aCgaSH3TZmA66nZZv8XrTg=' 'sha256-fx7W2fdFl2rQ7VM53EQ5zmHYX8HlU+bqY8zqGO35EXM=';"
        )
    return response


# ── Routers ─────────────────────────────────────────────────────────────────

app.include_router(auth_router)
app.include_router(accounting_router)
app.include_router(bond_pages_router)
app.include_router(bonds_router)
app.include_router(public_bonds_router)
app.include_router(calculators_router)
app.include_router(legal_pages_router)
app.include_router(uchebnik_router)
app.include_router(uchebnik_articles_router)
app.include_router(uchebnik_articles_more_router)
app.include_router(_ofz_pages.router)
app.include_router(pdf_router)
app.include_router(portfolios_router)
app.include_router(portfolio_router)
app.include_router(settings_router)
app.include_router(admin_mail_router)
app.include_router(admin_router)
app.include_router(tbank_router)
app.include_router(waitlist_router)
app.include_router(watchlist_router)
app.include_router(billing_router)
app.include_router(support_router)

# Register all static file routes (favicon, icons, manifest, sw.js)
_register_static_routes(app)

# Extracted SPA assets (translations.js, etc.) live under app/ui/static/ and are
# served at /static/*. Cache-busting is via ?v=<sw-version> query in dashboard.html;
# /app HTML is always no-store, so a new deploy's HTML pulls the fresh ?v immediately.
app.mount("/static", StaticFiles(directory=str(_static_dir)), name="static")


# ── SEO / text routes ───────────────────────────────────────────────────────

@app.get("/robots.txt")
async def robots_txt():
    content = (
        "User-agent: GPTBot\n"
        "User-agent: OAI-SearchBot\n"
        "User-agent: ChatGPT-User\n"
        "User-agent: ClaudeBot\n"
        "User-agent: PerplexityBot\n"
        "User-agent: Google-Extended\n"
        "User-agent: Applebot-Extended\n"
        "User-agent: *\n"
        "Disallow: /app\n"
        "Disallow: /share/\n"
        "Disallow: /auth/\n"
        "Disallow: /portfolios/\n"
        "Disallow: /admin/\n"
        "Disallow: /support/\n"
        "Disallow: /billing/\n"
        "Disallow: /settings/\n"
        "Disallow: /bonds/\n"
        "Disallow: /tbank/\n"
        "Disallow: /watchlist/\n"
        "Disallow: /pdf/\n"
        "\n"
        "Sitemap: https://bondai.ru/sitemap.xml\n"
        "Sitemap: https://bondai.ru/sitemap-bonds.xml\n"
        + _ofz_pages.ROBOTS_SITEMAP_LINE
    )
    return Response(content.replace("https://bondai.ru", PUBLIC_SITE), media_type="text/plain")


@app.get("/sitemap.xml")
async def sitemap_xml():
    content = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        "  <url>\n"
        "    <loc>https://bondai.ru/</loc>\n"
        "    <lastmod>2026-04-25</lastmod>\n"
        "    <changefreq>weekly</changefreq>\n"
        "    <priority>1.0</priority>\n"
        "  </url>\n"
        "  <url>\n"
        "    <loc>https://bondai.ru/privacy</loc>\n"
        "    <lastmod>2026-03-13</lastmod>\n"
        "    <changefreq>monthly</changefreq>\n"
        "    <priority>0.3</priority>\n"
        "  </url>\n"
        "  <url>\n"
        "    <loc>https://bondai.ru/terms</loc>\n"
        "    <lastmod>2026-03-13</lastmod>\n"
        "    <changefreq>monthly</changefreq>\n"
        "    <priority>0.3</priority>\n"
        "  </url>\n"
        "  <url>\n"
        "    <loc>https://bondai.ru/uchebnik</loc>\n"
        "    <lastmod>2026-06-14</lastmod>\n"
        "    <changefreq>monthly</changefreq>\n"
        "    <priority>0.7</priority>\n"
        "  </url>\n"
        "  <url>\n"
        "    <loc>https://bondai.ru/uchebnik/doxodnost-ofz</loc>\n"
        "    <lastmod>2026-10-21</lastmod>\n"
        "    <changefreq>monthly</changefreq>\n"
        "    <priority>0.7</priority>\n"
        "  </url>\n"
        "  <url>\n"
        "    <loc>https://bondai.ru/uchebnik/nkd</loc>\n"
        "    <lastmod>2026-10-21</lastmod>\n"
        "    <changefreq>monthly</changefreq>\n"
        "    <priority>0.7</priority>\n"
        "  </url>\n"
        "  <url>\n"
        "    <loc>https://bondai.ru/uchebnik/oferta</loc>\n"
        "    <lastmod>2026-10-21</lastmod>\n"
        "    <changefreq>monthly</changefreq>\n"
        "    <priority>0.7</priority>\n"
        "  </url>\n"
        + "".join(
            "  <url>\n"
            f"    <loc>https://bondai.ru/uchebnik/{slug}</loc>\n"
            "    <lastmod>2026-10-21</lastmod>\n"
            "    <changefreq>monthly</changefreq>\n"
            "    <priority>0.7</priority>\n"
            "  </url>\n"
            for slug in _UCHEBNIK_MORE_SLUGS
        ) +
        "  <url>\n"
        "    <loc>https://bondai.ru/bond</loc>\n"
        "    <lastmod>2026-06-14</lastmod>\n"
        "    <changefreq>daily</changefreq>\n"
        "    <priority>0.8</priority>\n"
        "  </url>\n"
        "  <url>\n"
        "    <loc>https://bondai.ru/calc</loc>\n"
        "    <lastmod>2026-06-14</lastmod>\n"
        "    <changefreq>monthly</changefreq>\n"
        "    <priority>0.6</priority>\n"
        "  </url>\n"
        "  <url>\n"
        "    <loc>https://bondai.ru/calc/nkd</loc>\n"
        "    <lastmod>2026-06-14</lastmod>\n"
        "    <changefreq>monthly</changefreq>\n"
        "    <priority>0.7</priority>\n"
        "  </url>\n"
        "  <url>\n"
        "    <loc>https://bondai.ru/calc/ytm</loc>\n"
        "    <lastmod>2026-06-14</lastmod>\n"
        "    <changefreq>monthly</changefreq>\n"
        "    <priority>0.7</priority>\n"
        "  </url>\n"
        "</urlset>\n"
    )
    return Response(content.replace("https://bondai.ru", PUBLIC_SITE), media_type="application/xml")


@app.get("/llms.txt")
async def llms_txt():
    content = (
        "# Bond AI\n"
        "\n"
        "> Облигации Московской биржи, купоны и расчёты по дате сделки.\n\n"
        "## Открытые данные для агентов\n\n"
        "- [Поиск выпусков](https://bondai.ru/api/public/v1/bonds) — параметр q принимает ISIN, SECID или название. "
        "Переходите по detail к выпуску и по next к следующей странице каталога.\n"
        "- [Описание запросов и полей OpenAPI](https://bondai.ru/api/public/v1/openapi.json)\n"
        "- [Расчёт покупки](https://bondai.ru/calc/nkd) — в API calc/nkd передайте bond, settlement (ГГГГ-ММ-ДД), "
        "clean_price_pct (% номинала) и quantity (штуки). В ответе purchase_total, валюта, НКД, даты купона и ссылка calculator. "
        "Для доходности к погашению используйте calc/ytm. Неизвестная доходность обозначена null.\n\n"
        "## Продукт\n"
        "\n"
        "- [Главная страница](https://bondai.ru/): Управление портфелем облигаций с AI-аналитикой и данными MOEX\n"
        "- [Учебник по облигациям](https://bondai.ru/uchebnik): Что такое YTM (доходность к погашению), НКД, оферта, виды облигаций (ОФЗ, корпоративные, ВДО), флоатеры и риски — образовательный материал для инвесторов\n"
        "- [Как посчитать доходность ОФЗ](https://bondai.ru/uchebnik/doxodnost-ofz): Купонная, текущая и эффективная доходность к погашению (YTM): формулы и пример с числами\n"
        "- [НКД по облигациям](https://bondai.ru/uchebnik/nkd): Что такое накопленный купонный доход, как он считается и почему сумма сделки отличается от котировки\n"
        "- [Оферта по облигации](https://bondai.ru/uchebnik/oferta): Put и call оферты, доходность к оферте и что учесть держателю\n"
        + "".join(
            f"- [{_UCHEBNIK_LINKS[slug][0]}](https://bondai.ru/uchebnik/{slug}): {_UCHEBNIK_LINKS[slug][1]}\n"
            for slug in _UCHEBNIK_MORE_SLUGS
        ) +
        "".join(_ofz_pages.LLMS_TXT_LINES) +
        "- [Каталог облигаций MOEX](https://bondai.ru/bond): Все торгуемые облигации Московской биржи (ОФЗ и корпоративные) — у каждой бумаги своя страница /bond/{тикер} с ценой, доходностью YTM, купонами, офертой и кредитным рейтингом\n"
        "- [Калькулятор НКД](https://bondai.ru/calc/nkd): Онлайн-расчёт накопленного купонного дохода облигации по ставке или размеру купона\n"
        "- [Калькулятор доходности YTM](https://bondai.ru/calc/ytm): Онлайн-расчёт эффективной, простой и текущей доходности облигации к погашению\n"
        "- [Политика конфиденциальности](https://bondai.ru/privacy): Обработка персональных данных по ФЗ-152\n"
        "- [Условия использования](https://bondai.ru/terms): Условия использования сервиса\n"
        "\n"
        "## Ключевые возможности\n"
        "\n"
        "- Каталог обновляется из MOEX ISS. Время получения справочных данных указано в API\n"
        "- AI-подбор портфеля по риск-профилю (от консервативного до агрессивного) на базе Claude\n"
        "- Купонный календарь с Telegram-уведомлениями о выплатах\n"
        "- Импорт портфеля из Т-Банк (Т-Инвестиции) по API\n"
        "- Мониторинг кредитных рейтингов (SmartLab + MOEX) с ежедневным обновлением\n"
        "- PDF-экспорт и совместные ссылки на портфель с защитой паролем\n"
        "- Список наблюдения с ценовыми алертами\n"
        "\n"
        "## Контакт\n"
        "\n"
        "- Email: support@bondai.ru\n"
    )
    return Response(content.replace("https://bondai.ru", PUBLIC_SITE), media_type="text/plain; charset=utf-8")


# Donate: expose configured payment links to the frontend. Empty when unset →
# the dashboard hides the "Поддержать проект" button. Public, no auth.
@app.get("/donate-info")
async def donate_info():
    from app.services import yookassa_service
    return {
        # yookassa: пожертвование суммой на выбор через ЮKassa (POST /billing/donate)
        "yookassa": yookassa_service.enabled(),
        "enabled": bool(settings.donate_url or settings.donate_sbp_url),
        "url": settings.donate_url,
        "sbp_url": settings.donate_sbp_url,
    }


# ── Search-engine verification & IndexNow ───────────────────────────────────
# Yandex.Webmaster file-method: it expects /yandex_<token>.html to return a body
# containing the token. We serve exactly the file Yandex looks for, sourced from
# MVP_YANDEX_VERIFICATION, so verification needs only an .env value (no redeploy).
@app.api_route("/yandex_{token}.html", methods=["GET", "HEAD"])
async def yandex_verification(token: str):
    expected = settings.yandex_verification
    if not expected or token != expected:
        return Response("Not Found", status_code=404, media_type="text/plain")
    # Serve byte-for-byte the file Yandex.Webmaster generated (it checks the
    # body contains "Verification: <token>").
    body = (
        "<html>\n"
        "    <head>\n"
        '        <meta http-equiv="Content-Type" content="text/html; charset=UTF-8">\n'
        "    </head>\n"
        "    <body>Verification: " + expected + "</body>\n"
        "</html>\n"
    )
    return Response(body, media_type="text/html")


# Google Search Console file-method: GSC checks /google<token>.html contains the
# line "google-site-verification: google<token>.html". Served from
# MVP_GOOGLE_VERIFICATION (the bare token, without the "google" prefix/suffix).
@app.api_route("/google{token}.html", methods=["GET", "HEAD"])
async def google_verification(token: str):
    expected = settings.google_verification
    if not expected or token != expected:
        return Response("Not Found", status_code=404, media_type="text/plain")
    return Response("google-site-verification: google" + expected + ".html",
                    media_type="text/html")


# IndexNow: serving /<key>.txt (body = the key) proves key ownership to
# Yandex/Bing, which then accept instant index-submission pings for our URLs.
@app.api_route("/{key}.txt", methods=["GET", "HEAD"])
async def indexnow_key_file(key: str):
    configured = settings.indexnow_key
    if configured and key == configured:
        return Response(configured, media_type="text/plain")
    return Response("Not Found", status_code=404, media_type="text/plain")


# ── HTML pages ──────────────────────────────────────────────────────────────

# Public, static marketing/legal pages — cacheable at the edge (improves GEO/crawl).
_PUBLIC_HTML_PAGES: dict[str, Path] = {
    "/":        landing_path,
    "/landing": landing_path,
}
# Private app shells — never cache (per-user data is fetched client-side).
_PRIVATE_HTML_PAGES: dict[str, Path] = {
    "/app":          dashboard_path,
    "/all":          dashboard_path,
    "/admin/promo":  dashboard_path,  # legacy deep-link (kept); other tabs use /admin#<tab>
}
# 5min freshness + day-long stale-while-revalidate: deploys propagate in minutes,
# repeat views render instantly from cache while the browser revalidates in the
# background. (Plain max-age=3600 made redesigns invisible for up to an hour.)
_PUBLIC_CACHE_HEADERS = {"Cache-Control": "public, max-age=300, stale-while-revalidate=86400"}

for _page_url, _page_path in {**_PUBLIC_HTML_PAGES, **_PRIVATE_HTML_PAGES}.items():
    _headers = _PUBLIC_CACHE_HEADERS if _page_url in _PUBLIC_HTML_PAGES else _NO_CACHE_HEADERS
    def _make_page_handler(fp: Path = _page_path, hdrs: dict = _headers):
        async def handler() -> HTMLResponse:
            return HTMLResponse(fp.read_text(encoding="utf-8"), headers=hdrs)
        return handler
    app.api_route(_page_url, response_class=HTMLResponse, methods=["GET", "HEAD"])(_make_page_handler())


# ── Share endpoints ─────────────────────────────────────────────────────────

@app.get("/share/{share_token}", response_class=HTMLResponse)
async def view_shared_portfolio(share_token: str) -> HTMLResponse:
    """View shared portfolio page (public endpoint, no auth required)."""
    portfolio = storage_service.get_portfolio_by_share_token(share_token)
    if not portfolio or (portfolio.get("share_expires_at") and portfolio["share_expires_at"] <= int(time.time())):
        err_html = error_page_html(
            "\U0001f517", "Ссылка истекла или неверна",
            "Портфель по этой ссылке больше не доступен.",
            title="Портфель не найден — Bond AI",
        )
        return HTMLResponse(err_html, status_code=404, headers={"Cache-Control": "no-store"})

    page = dashboard_path.read_text(encoding="utf-8")
    # Превью (title/og) видит любой, у кого есть ссылка, без пароля — имя защищённого портфеля в него не кладём.
    if portfolio.get("share_password_hash"):
        name = "Портфель облигаций"
    else:
        name = portfolio.get("name") or "Портфель облигаций"
    title = html.escape(f"{name} — Bond AI", quote=True)
    desc = html.escape("Портфель облигаций в Bond AI: состав, доходность и купонный календарь.", quote=True)
    og = (
        f'<meta property="og:type" content="website">\n'
        f'    <meta property="og:title" content="{title}">\n'
        f'    <meta property="og:description" content="{desc}">\n'
        f'    <meta property="og:image" content="https://bondai.ru/og-image.png">\n'
    )
    page = page.replace("<title>Bond AI</title>", f"<title>{title}</title>\n    {og}", 1)
    html_out = page.replace(
        "<!-- __SHARE_INJECT__ -->",
        f"<script>window.shareToken={json.dumps(share_token)};window.isSharedView=true;</script>",
        1,
    )
    return HTMLResponse(html_out, headers=_NO_CACHE_HEADERS)


@app.get("/share/{share_token}/table")
async def get_shared_portfolio_table(
    portfolio: dict = Depends(get_shared_portfolio),
) -> dict:
    """Shared portfolio table (public, no auth)."""
    rows = await portfolio_service.get_table(portfolio["id"])
    return {"items": rows}


@app.get("/share/{share_token}/snapshots")
async def get_shared_portfolio_snapshots(
    days: int = 90,
    portfolio: dict = Depends(get_shared_portfolio),
) -> list[dict]:
    """Portfolio value history for shared view (public, no auth)."""
    if days not in (7, 30, 90, 365):
        days = 90
    return storage_service.get_portfolio_snapshots(portfolio["id"], days)


# ── Utility endpoints ───────────────────────────────────────────────────────

@app.get("/api-info")
async def api_info() -> dict[str, str]:
    return {
        "service": "MVP LLM Portfolio API",
        "docs": "/docs",
        "health": "/health",
        "dashboard": "/",
    }


def _db_ping() -> None:
    conn = storage_service._connect()
    try:
        conn.execute("SELECT 1").fetchone()
    finally:
        conn.close()


@app.get("/health")
async def health() -> dict[str, Any]:
    """Всегда 200, пока жив процесс (на это опираются deploy.sh и nginx).

    Состояние зависимостей — в полях тела, без сетевых вызовов наружу.
    """
    try:
        await asyncio.wait_for(asyncio.to_thread(_db_ping), timeout=2.0)
        db_ok = True
    except Exception:
        logger.warning("health: db ping failed", exc_info=True)
        db_ok = False
    age = _cache_age_s()
    return {
        "status": "ok",
        "db_ok": db_ok,
        "cache_age_s": None if age is None else round(age, 1),
    }
