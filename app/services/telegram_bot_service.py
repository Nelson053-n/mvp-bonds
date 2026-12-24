"""Public Telegram bot for bond lookup by ticker/name.

Long-polling (getUpdates) loop that runs in the leader worker when
MVP_TG_BOT_TOKEN is set. Answers /start and free-text queries: a query is
matched against the cached MOEX bond list; an exact ticker shows a bond card,
several matches show inline-keyboard choices, no match offers the catalog.

No webhook / public route needed — Telegram is polled outbound over HTTPS.
The bot is read-only: it never touches user data or the DB.
"""
from __future__ import annotations

import asyncio
import hmac
import logging
import re
import time
from datetime import date
from html import escape as h

import httpx

from app.config import settings
from app.services.moex_service import moex_service, valid_secid
from app.services.storage_service import storage_service
from app.services.telegram_net import telegram_transport

logger = logging.getLogger(__name__)

_API = "https://api.telegram.org/bot{token}/{method}"
_BASE_URL = "https://bondai.ru"
_POLL_TIMEOUT = 30          # long-poll seconds
_HTTP_TIMEOUT = _POLL_TIMEOUT + 15
_MAX_CHOICES = 6            # inline buttons for ambiguous queries

_MONTHS_GEN = ["", "января", "февраля", "марта", "апреля", "мая", "июня",
               "июля", "августа", "сентября", "октября", "ноября", "декабря"]
_CCY_SIGN = {"SUR": "₽", "RUB": "₽", "USD": "$", "EUR": "€", "CNY": "¥", "CHF": "₣"}


def _fmt_date(d: date | None) -> str | None:
    if d is None:
        return None
    return f"{d.day} {_MONTHS_GEN[d.month]} {d.year}"


def _fmt_money(v: float | None, digits: int = 2) -> str | None:
    if v is None:
        return None
    return f"{v:,.{digits}f}".replace(",", " ").replace(".", ",")


def _freq_text(period_days: int | None) -> str | None:
    if not period_days or period_days <= 0:
        return None
    if period_days <= 35:
        return "ежемесячно"
    if period_days <= 100:
        return "ежеквартально"
    if period_days <= 200:
        return "раз в полгода"
    return "раз в год"


# ── Bond search over the shared cached list ──────────────────────────────────

async def _all_bonds() -> list[dict]:
    from app.api import bonds as bonds_api
    try:
        return await bonds_api._get_bonds_cached()
    except Exception as exc:
        logger.warning("tg-bot: bonds cache fetch failed: %s", exc)
        return []


async def _search(query: str) -> list[dict]:
    """Match query against ticker/name. Exact ticker match floats to the top."""
    q = query.strip().upper()
    if not q:
        return []
    bonds = await _all_bonds()
    exact, partial = [], []
    for b in bonds:
        ticker = (b.get("ticker") or "").upper()
        name = (b.get("name") or "").upper()
        if ticker == q:
            exact.append(b)
        elif q in ticker or q in name:
            partial.append(b)
    # Shorter names first among partials — usually the most relevant issue.
    partial.sort(key=lambda b: len(b.get("name") or ""))
    return exact + partial


# ── Message formatting ───────────────────────────────────────────────────────

_START_TEXT = (
    "👋 <b>Bond AI</b> — поиск облигаций Московской биржи.\n\n"
    "Пришлите <b>тикер</b> или <b>название</b> бумаги — покажу цену, доходность, "
    "купон, рейтинг и даты.\n\n"
    "Примеры:\n"
    "• <code>SU26238RMFS4</code>\n"
    "• <code>Сбер</code>\n"
    "• <code>ОФЗ 26240</code>\n\n"
    "📊 Каталог и калькуляторы: bondai.ru/bond"
)

_HELP_TEXT = (
    "Пришлите тикер или название облигации — например <code>SU26238RMFS4</code> "
    "или <code>Сбер</code>. Я найду бумагу и покажу её параметры.\n\n"
    "Команды: /start — начать, /help — помощь, /donate — поддержать проект."
)


def _bond_kind(secid: str, board: str | None) -> str:
    if board == "TQOB" or secid.upper().startswith("SU"):
        return "ОФЗ"
    return "Корпоративная облигация"


def _card_text(s, board: str | None) -> str:
    """HTML-formatted bond card for Telegram (parse_mode=HTML)."""
    today = date.today()
    ccy = _CCY_SIGN.get(s.face_unit, s.face_unit)
    price_rub = (s.clean_price_percent / 100.0 * s.nominal) if s.nominal else None

    # Yield-to-offer caveat (same logic as the web pages).
    near_offer = None
    if s.market_yield and s.market_yield > 100:
        for d in (s.offer_date, s.buyback_date):
            if d and d >= today and (near_offer is None or d < near_offer):
                near_offer = d

    lines = [f"<b>{h(s.name)}</b>  <code>{h(s.ticker)}</code>",
             f"<i>{_bond_kind(s.ticker, board)}</i>", ""]

    price_line = f"💰 Цена: <b>{_fmt_money(s.clean_price_percent)}%</b>"
    if price_rub:
        price_line += f" (~{_fmt_money(price_rub)} {ccy})"
    lines.append(price_line)

    if s.market_yield:
        if near_offer:
            lines.append(f"📈 Доходность к оферте: <b>{_fmt_money(s.market_yield)}%</b>")
        else:
            lines.append(f"📈 Доходность (YTM): <b>{_fmt_money(s.market_yield)}%</b>")

    if s.coupon_rate:
        coup = f"🎫 Купон: <b>{_fmt_money(s.coupon_rate)}%</b>"
        if s.coupon:
            coup += f" ({_fmt_money(s.coupon)} ₽"
            freq = _freq_text(s.coupon_period)
            coup += f", {freq})" if freq else ")"
        if s.is_floater:
            coup += " — флоатер"
        lines.append(coup)

    if s.next_coupon_date and s.next_coupon_date >= today:
        lines.append(f"📅 Следующий купон: {_fmt_date(s.next_coupon_date)}")
    if s.aci is not None:
        lines.append(f"💵 НКД: {_fmt_money(s.aci)} ₽")
    if s.maturity_date:
        lines.append(f"🏁 Погашение: {_fmt_date(s.maturity_date)}")
    if s.offer_date and s.offer_date >= today:
        lines.append(f"🔁 Оферта: {_fmt_date(s.offer_date)}")
    if s.company_rating:
        lines.append(f"⭐ Рейтинг: <b>{h(s.company_rating)}</b>")
    if s.is_qual:
        lines.append("🔒 Только для квалифицированных инвесторов")

    if near_offer:
        lines.append("")
        lines.append("⚠️ Доходность показана к оферте, не к погашению.")

    lines.append("")
    lines.append("<i>Данные MOEX. Не индивидуальная инвестиционная рекомендация.</i>")
    return "\n".join(lines)


def _card_keyboard(secid: str) -> dict:
    return {"inline_keyboard": [[
        {"text": "🔗 Открыть на bondai.ru", "url": f"{_BASE_URL}/bond/{secid}"},
    ]]}


def _choices_keyboard(matches: list[dict]) -> dict:
    rows = []
    for b in matches[:_MAX_CHOICES]:
        ticker = b["ticker"]
        label = f"{b.get('name') or ticker} · {ticker}"
        if len(label) > 60:
            label = label[:57] + "…"
        rows.append([{"text": label, "callback_data": f"b:{ticker}"}])
    return {"inline_keyboard": rows}


# ── Telegram API helpers ─────────────────────────────────────────────────────

class TelegramBotService:
    def __init__(self) -> None:
        self._token = ""
        self._running = False

    @staticmethod
    def _resolve_token() -> str:
        """Токен бота: сначала app_settings (задаётся в UI), потом env.

        Весь остальной код проекта (notification_service, алерты фоновых
        задач) читает tg_bot_token из БД, и админ задаёт его в панели.
        Бот же смотрел только в env — при заданном в UI токене
        MVP_TG_BOT_TOKEN оставался пустым, enabled=False, и публичный поиск
        облигаций молча не запускался, хотя сам бот был жив.
        """
        try:
            token = storage_service.get_setting("tg_bot_token", "")
        except Exception:
            # БД может быть недоступна на раннем старте — тогда решает env.
            logger.warning("tg-bot: не удалось прочитать tg_bot_token из БД")
            token = ""
        return (token or settings.tg_bot_token or "").strip()

    @property
    def enabled(self) -> bool:
        return bool(self._resolve_token())

    def link_digest(self, nonce: str) -> str:
        # A link issued for a previous bot configuration must stop working.
        token = self._token or self._resolve_token()
        identity = settings.tg_bot_username.casefold()
        return hmac.digest(token.encode(), f"{identity}:{nonce}".encode(), "sha256").hex()

    async def verified_link_name(self) -> str | None:
        """Check the effective polling identity before issuing a recovery link."""
        token = self._resolve_token()
        if not token or (self._token and self._token != token):
            return None
        try:
            async with httpx.AsyncClient(timeout=8, transport=telegram_transport(),
                                         follow_redirects=False, trust_env=False) as client:
                response = await client.get(_API.format(token=token, method="getMe"))
                data = response.json()
                bot = data["result"]
                name = bot["username"]
                if (response.status_code == 200 and data["ok"] and bot["is_bot"]
                        and re.fullmatch(r"[a-zA-Z0-9_]{5,32}", name)
                        and name.casefold() == settings.tg_bot_username.casefold()
                        and self._resolve_token() == token):
                    return name
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            pass
        return None

    async def _call(self, client: httpx.AsyncClient, method: str, **payload):
        url = _API.format(token=self._token, method=method)
        # getUpdates на проде падал ReadError('') через 0.1с — раньше, чем
        # Telegram мог ответить: keep-alive соединение от прошлого long-poll
        # уже закрыто на той стороне. Повтор идёт по новому соединению.
        # Только для getUpdates: он идемпотентен, а sendMessage при повторе
        # мог бы уйти дважды.
        attempts = 2 if method == "getUpdates" else 1
        for attempt in range(attempts):
            started = time.monotonic()
            try:
                resp = await client.post(url, json=payload)
                data = resp.json()
                if not data.get("ok"):
                    logger.warning("tg-bot %s failed: %s", method, data.get("description"))
                return data
            except (httpx.ReadError, httpx.RemoteProtocolError) as exc:
                if attempt + 1 < attempts:
                    logger.debug("tg-bot %s: %s, повтор", method, type(exc).__name__)
                    continue
                err = exc
            except Exception as exc:
                err = exc
            # str() у сетевых исключений httpx бывает пустым — в логе было
            # «getUpdates error: » без причины. Тип и длительность отличают
            # таймаут от обрыва соединения посреди long-poll.
            logger.warning(
                "tg-bot %s error: %s %r after %.1fs",
                method, type(err).__name__, err, time.monotonic() - started,
            )
            return {"ok": False}

    async def _send(self, client, chat_id, text, keyboard=None):
        payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                   "disable_web_page_preview": True}
        if keyboard:
            payload["reply_markup"] = keyboard
        await self._call(client, "sendMessage", **payload)

    async def _answer_card(self, client, chat_id, secid: str):
        # callback_data присылает клиент Telegram — модифицированный может
        # прислать что угодно (аудит M7): невалидный тикер — без похода в MOEX
        # и без ERROR-трассировки в лог.
        if not valid_secid(secid.upper().strip()):
            await self._send(client, chat_id, "Бумага не найдена. Попробуйте другой тикер.")
            return
        try:
            snap = await moex_service.get_bond_snapshot(secid)
        except Exception:  # noqa: BLE001 - any failure → friendly msg
            logger.exception("tg-bot: snapshot failed for %s", secid)
            await self._send(client, chat_id,
                             "Не удалось получить данные по этой бумаге. "
                             "Попробуйте другой тикер или каталог bondai.ru/bond")
            return
        board = None
        for b in await _all_bonds():
            if b["ticker"] == snap.ticker:
                board = b.get("board")
                break
        await self._send(client, chat_id, _card_text(snap, board), _card_keyboard(snap.ticker))

    async def _handle_query(self, client, chat_id, query: str):
        matches = await _search(query)
        if not matches:
            await self._send(
                client, chat_id,
                f"По запросу «{h(query)}» ничего не нашёл.\n\n"
                "Проверьте тикер или название, либо посмотрите каталог: bondai.ru/bond",
            )
            return
        # Exact single ticker, or a clearly dominant first match → card directly.
        if matches[0]["ticker"].upper() == query.strip().upper() or len(matches) == 1:
            await self._answer_card(client, chat_id, matches[0]["ticker"])
            return
        # Several matches → let the user pick.
        await self._send(
            client, chat_id,
            f"Нашёл {len(matches)} бумаг по запросу «{h(query)}». Выберите:",
            _choices_keyboard(matches),
        )

    async def _handle_update(self, client, update: dict):
        # Telegram Stars: must answer pre_checkout within seconds to allow payment.
        pcq = update.get("pre_checkout_query")
        if pcq:
            await self._call(client, "answerPreCheckoutQuery",
                             pre_checkout_query_id=pcq["id"], ok=True)
            return

        # Inline button press → bond card or donate amount.
        cb = update.get("callback_query")
        if cb:
            await self._call(client, "answerCallbackQuery", callback_query_id=cb["id"])
            data = cb.get("data") or ""
            chat_id = cb.get("message", {}).get("chat", {}).get("id")
            if chat_id and data.startswith("b:"):
                await self._answer_card(client, chat_id, data[2:])
            elif chat_id and data.startswith("don:"):
                await self._send_donate_invoice(client, chat_id, data[4:])
            return

        msg = update.get("message") or update.get("edited_message")
        if not msg:
            return
        chat_id = msg.get("chat", {}).get("id")

        # Successful Stars payment → thank the supporter.
        if msg.get("successful_payment"):
            await self._send(client, chat_id,
                             "🙏 Спасибо за поддержку Bond AI! Это помогает развивать проект.")
            return

        text = (msg.get("text") or "").strip()
        if not chat_id or not text:
            return

        if text.startswith("/start link_"):
            await self._link_account(client, msg, text[len("/start link_"):].strip())
        elif text.startswith("/start"):
            await self._send(client, chat_id, _START_TEXT)
        elif text.startswith("/help"):
            await self._send(client, chat_id, _HELP_TEXT)
        elif text.startswith("/donate"):
            await self._send_donate_menu(client, chat_id)
        elif text.startswith("/"):
            await self._send(client, chat_id, _HELP_TEXT)
        else:
            await self._handle_query(client, chat_id, text)

    async def _link_account(self, client, msg: dict, nonce: str) -> None:
        """Привязать этот чат к аккаунту по одноразовому коду из настроек bondai.

        Код выдаёт /auth/me/telegram/link залогиненному пользователю; Start с ним
        нажимает сам владелец чата — так доказывается, что чат его (аудит
        12.10.2026, M2). Только личный чат: в группу коды и алерты не шлём.
        """
        chat = msg.get("chat", {})
        chat_id = chat.get("id")
        if chat.get("type") != "private":
            # Сам код в лог не пишем — это одноразовый секрет привязки.
            logger.info("tg_link_failed: reason=not_private chat_id=%s type=%s", chat_id, chat.get("type"))
            await self._send(client, chat_id, "Подключение работает только в личном чате с ботом.")
            return
        user_id = None
        if nonce and (not self._token or self._token == self._resolve_token()):
            user_id = storage_service.consume_tg_link_nonce(self.link_digest(nonce), int(time.time()))
        if user_id is None:
            # Неудачи тоже видны в логе: 13.10 привязка у пользователя не
            # подтвердилась, и по логу нельзя было понять — не нажал Start или
            # код устарел.
            logger.info("tg_link_failed: reason=expired_or_used chat_id=%s", chat_id)
            await self._send(client, chat_id,
                             "Ссылка устарела или уже использована. Нажмите «Подключить Telegram» "
                             "в настройках bondai.ru ещё раз.")
            return
        storage_service.update_user_tg_chat_id(user_id, str(chat_id))
        user = storage_service.get_user_by_id(user_id) or {}
        logger.info("AUDIT tg_link: user_id=%d chat_id=%s", user_id, chat_id)
        await self._send(client, chat_id,
                         f"✅ Telegram подключён к аккаунту <b>{h(user.get('username', ''))}</b> на bondai.ru.\n"
                         "Сюда будут приходить коды восстановления пароля и уведомления.")

    async def _send_donate_menu(self, client, chat_id):
        """Offer preset Telegram Stars amounts to support the project."""
        kb = {"inline_keyboard": [[
            {"text": "⭐ 50", "callback_data": "don:50"},
            {"text": "⭐ 100", "callback_data": "don:100"},
            {"text": "⭐ 250", "callback_data": "don:250"},
            {"text": "⭐ 500", "callback_data": "don:500"},
        ]]}
        await self._send(
            client, chat_id,
            "☕ <b>Поддержать Bond AI</b>\n\n"
            "Проект бесплатный. Если он вам полезен — поддержите развитие звёздами Telegram. "
            "Выберите сумму:",
            kb,
        )

    async def _send_donate_invoice(self, client, chat_id, amount_str):
        try:
            amount = int(amount_str)
        except ValueError:
            return
        if amount < 1 or amount > 100000:
            return
        # Telegram Stars: currency XTR, empty provider_token, prices in whole stars.
        await self._call(
            client, "sendInvoice",
            chat_id=chat_id,
            title="Поддержка Bond AI",
            description="Добровольная поддержка развития проекта Bond AI.",
            payload=f"donate-{amount}",
            provider_token="",
            currency="XTR",
            prices=[{"label": f"{amount} ⭐", "amount": amount}],
        )

    async def run_polling(self) -> None:
        """Long-poll Telegram getUpdates until cancelled. Safe to await in a task."""
        self._token = self._resolve_token()
        if not self._token:
            return
        self._running = True
        offset = 0
        logger.info("tg-bot: starting long-polling")
        async with httpx.AsyncClient(
            timeout=_HTTP_TIMEOUT, transport=telegram_transport(),
        ) as client:
            # Drop any webhook so getUpdates works; ignore failure.
            await self._call(client, "deleteWebhook", drop_pending_updates=False)
            while self._running:
                try:
                    data = await self._call(
                        client, "getUpdates",
                        offset=offset, timeout=_POLL_TIMEOUT,
                        allowed_updates=["message", "edited_message", "callback_query",
                                         "pre_checkout_query"],
                    )
                    if not data.get("ok"):
                        await asyncio.sleep(3)
                        continue
                    for upd in data.get("result", []):
                        offset = max(offset, upd["update_id"] + 1)
                        try:
                            await self._handle_update(client, upd)
                        except Exception:
                            logger.exception("tg-bot: handler error")
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    logger.warning("tg-bot: poll error: %s", exc)
                    await asyncio.sleep(3)
        logger.info("tg-bot: polling stopped")

    def stop(self) -> None:
        self._running = False


telegram_bot_service = TelegramBotService()
