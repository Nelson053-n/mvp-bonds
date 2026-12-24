"""Ящик поддержки: чтение входящих по IMAP и отправка ответов по SMTP.

Письма хранятся в SQLite (mail_messages), админка читает только оттуда.
Входящие подтягивает фоновый цикл в leader-воркере; IMAP-сессия блокирующая,
поэтому всегда уходит в поток (иначе воркер замирает до таймаута сети).
Тело показывается только текстом: HTML-часть письма приводится к тексту
здесь же, в админке она не рендерится.
"""
from __future__ import annotations

import asyncio
import html
import imaplib
import logging
import re
import smtplib
import ssl
from datetime import datetime, timezone
from email import message_from_bytes, policy
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate, make_msgid, parsedate_to_datetime
from typing import NamedTuple

from app.config import settings
from app.services.mailer import SENDER_NAME
from app.services.storage_service import storage_service

logger = logging.getLogger(__name__)

_TIMEOUT = 20
_BODY_LIMIT = 20000
_FIRST_SYNC_LIMIT = 100   # при пустой базе тянем только последние N писем
_BATCH_LIMIT = 100
_SYNC_INTERVAL = 120
_KEY_VALIDITY = "mail_imap_uidvalidity"   # + «_<ящик>»
_KEY_LAST_UID = "mail_imap_last_uid"      # + «_<ящик>»

_sync_lock = asyncio.Lock()


class Account(NamedTuple):
    """Ящик, который читаем по IMAP и с которого отвечаем по SMTP.

    support — ящик поддержки (MVP_MAIL_*): обращения пользователей и ответы.
    alert   — ящик системных писем (MVP_SMTP_*): алерты бота, служебные
              сообщения Beget. Читаем его же, чтобы всё было в одной админке.
    """

    key: str
    user: str
    password: str
    address: str


def accounts() -> list[Account]:
    out: list[Account] = []
    if settings.mail_user and settings.mail_password and settings.mail_from:
        out.append(Account("support", settings.mail_user, settings.mail_password, settings.mail_from))
    if (settings.smtp_user and settings.smtp_password and settings.smtp_from
            and settings.smtp_from.lower() != (settings.mail_from or "").lower()):
        out.append(Account("alert", settings.smtp_user, settings.smtp_password, settings.smtp_from))
    return out


def account(key: str) -> Account | None:
    return next((a for a in accounts() if a.key == key), None)


def mail_configured() -> bool:
    return bool(accounts() and settings.smtp_host)


def _html_to_text(raw: str) -> str:
    raw = re.sub(r"(?is)<(script|style).*?</\1>", "", raw)
    raw = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>", "\n", raw)
    text = html.unescape(re.sub(r"<[^>]+>", "", raw))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


_MAX_MAIL_BYTES = 5 * 1024 * 1024


def parse_message(raw: bytes) -> dict:
    """Письмо → поля для mail_messages."""
    if len(raw) > _MAX_MAIL_BYTES or raw.count(b"\n--") > 256:
        raise ValueError("Message exceeds limits")
    msg = message_from_bytes(raw, policy=policy.default)
    stack = [(msg, 0)]
    count = 0
    while stack:
        node, depth = stack.pop()
        count += 1
        if depth > 16 or count > 128:
            raise ValueError("MIME structure exceeds limits")
        stack.extend((child, depth + 1) for child in node.iter_parts())
    part = msg.get_body(preferencelist=("plain", "html"))
    body = ""
    if part is not None:
        try:
            body = part.get_content()
        except Exception:
            body = ""
        if part.get_content_type() == "text/html":
            body = _html_to_text(body[:_BODY_LIMIT * 4])
    names = [a.get_filename() or "без имени" for a in msg.iter_attachments()]
    if names:
        body += "\n\n[Вложения не отображаются: " + ", ".join(names) + "]"
    try:
        dt = parsedate_to_datetime(str(msg["Date"]))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    except Exception:
        dt = datetime.now(timezone.utc)
    return {
        "msg_id": (str(msg["Message-ID"]).strip() if msg["Message-ID"] else None),
        "from_addr": str(msg["From"] or ""),
        "to_addr": str(msg["To"] or ""),
        "cc": str(msg["Cc"] or ""),
        "subject": str(msg["Subject"] or ""),
        "in_reply_to": (str(msg["In-Reply-To"]).strip() if msg["In-Reply-To"] else None),
        "body": body.strip()[:_BODY_LIMIT],
        "date": dt.astimezone(timezone.utc).isoformat(),
    }


def _sync_sync(acc: Account) -> int:
    """Подтянуть новые письма одного ящика; возвращает число добавленных."""
    box = next(b for b in storage_service.mail_capacity(acc.key) if b["mailbox"] == acc.key)
    space = box["inbox_limit"] + box["archive_limit"] - box["inbox"] - box["archive"]
    if space <= 0:
        return 0
    imap = imaplib.IMAP4_SSL(settings.mail_imap_host, settings.mail_imap_port,
                             ssl_context=ssl.create_default_context(), timeout=_TIMEOUT)
    added = 0
    try:
        imap.login(acc.user, acc.password)
        imap.select("INBOX", readonly=True)
        validity = ""
        typ, data = imap.response("UIDVALIDITY")
        if data and data[0]:
            validity = data[0].decode() if isinstance(data[0], bytes) else str(data[0])
        key_uid, key_validity = f"{_KEY_LAST_UID}_{acc.key}", f"{_KEY_VALIDITY}_{acc.key}"
        saved_uid = storage_service.get_setting(key_uid, "")
        if not saved_uid and acc.key == "support":
            # Переносим курсор, который вёл единственный ящик до появления второго.
            saved_uid = storage_service.get_setting(_KEY_LAST_UID, "")
            if saved_uid:
                storage_service.set_setting(key_uid, saved_uid)
        last_uid = int(saved_uid or 0)
        if validity and storage_service.get_setting(key_validity, "") != validity:
            # UID после смены UIDVALIDITY несравнимы со старыми; дубли отсекает msg_id
            last_uid = 0
            storage_service.set_setting(key_uid, '0')
            storage_service.set_setting(key_validity, validity)
        # Bound the UID range even on the first sync of a large mailbox.
        _, hint = imap.response("UIDNEXT")
        if not hint or not hint[0]:
            typ, status = imap.status("INBOX", "(UIDNEXT)")
            hint = re.findall(rb"UIDNEXT (\d+)", status[0] or b"") if typ == "OK" else []
        if not hint:
            raise ValueError("IMAP UIDNEXT unavailable")
        newest = int(hint[0]) - 1
        first = last_uid + 1 if last_uid else max(1, newest - 999)
        if first > newest:
            return 0
        end = min(first + 999, newest)
        typ, data = imap.uid("SEARCH", None, "UID", f"{first}:{end}")
        if typ != "OK":
            raise ValueError("IMAP UID search failed")
        new = sorted(int(u) for u in (data[0] or b"").split() if first <= int(u) <= end)
        if not new:
            storage_service.set_setting(key_uid, str(end))
            return 0
        if last_uid == 0:
            new = new[-_FIRST_SYNC_LIMIT:]
        budget = 2 * _MAX_MAIL_BYTES
        for uid in new[:min(space, _BATCH_LIMIT)]:
            typ, meta = imap.uid("FETCH", str(uid), "(RFC822.SIZE)")
            size = re.search(rb"RFC822\.SIZE (\d+)", b" ".join(x for x in meta if isinstance(x, bytes)))
            if typ != "OK" or not size:
                break
            try:
                if int(size[1]) > _MAX_MAIL_BYTES:
                    raise ValueError("Message exceeds limits")
                if int(size[1]) > budget:
                    break
                budget -= int(size[1])
                typ, parts = imap.uid("FETCH", str(uid), f"(BODY.PEEK[]<0.{_MAX_MAIL_BYTES + 1}>)")
                raw = next((p[1] for p in parts if isinstance(p, tuple)), None)
                if typ != "OK" or not raw or len(raw) != int(size[1]):
                    break
                m = parse_message(raw)
                if any(len(v or "") > 4096 for k, v in m.items() if k != "body"):
                    raise ValueError("Header too long")
            except (ValueError, RecursionError, LookupError, TypeError, OverflowError):
                logger.warning("Oversized or invalid mail uid=%d", uid)
                m = dict(msg_id=f"limited-{acc.key}-{validity}-{uid}", from_addr="", to_addr="",
                         subject="Откройте письмо в почтовом ящике",
                         body=f"Письмо UID {uid} превышает лимиты обработки. Оригинал сохранён на сервере.",
                         date=datetime.now(timezone.utc).isoformat(), cc="", in_reply_to="")
            if storage_service.add_mail("in", m.pop("msg_id") or f"imap-{uid}", mailbox=acc.key, **{
                        k: m[k] for k in ("from_addr", "to_addr", "subject", "body", "date", "cc", "in_reply_to")}):
                added += 1
            last_uid = uid
            storage_service.set_setting(key_uid, str(last_uid))
    finally:
        try:
            imap.logout()
        except Exception:
            pass
    return added


async def sync_inbox(only: str | None = None) -> int:
    """Одна синхронизация всех ящиков; параллельные вызовы (цикл и кнопка) не пересекаются.

    Сбой одного ящика не мешает прочитать второй: ошибка уходит в лог.
    """
    async with _sync_lock:
        total = 0
        for acc in accounts():
            if only and acc.key != only:
                continue
            try:
                total += await asyncio.to_thread(_sync_sync, acc)
            except Exception as exc:
                logger.warning("support mail sync %s failed: %s %s", acc.key, type(exc).__name__, exc)
        return total


def _send_sync(acc: Account, to: str, cc: str, subject: str, body: str,
               in_reply_to: str | None) -> str:
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = formataddr((SENDER_NAME, acc.address))
    msg["To"] = to
    if cc:
        msg["Cc"] = cc
    msg_id = make_msgid(domain=acc.address.rpartition("@")[2] or None)
    msg["Message-ID"] = msg_id
    msg["Date"] = formatdate(localtime=True)
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    rcpt = [a.strip() for a in (to + "," + cc).split(",") if a.strip()]
    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=_TIMEOUT) as smtp:
        smtp.ehlo()
        smtp.starttls(context=ssl.create_default_context())
        smtp.login(acc.user, acc.password)
        smtp.sendmail(acc.address, rcpt, msg.as_string())
    return msg_id


async def send_mail(to: str, subject: str, body: str, cc: str = "",
                    in_reply_to: str | None = None, mailbox: str = "support") -> int | None:
    """Отправить письмо с ящика (support по умолчанию) и записать в «Исходящие»."""
    acc = account(mailbox) or account("support")
    if acc is None:
        raise RuntimeError("Почтовый ящик не настроен")
    msg_id = await asyncio.to_thread(_send_sync, acc, to, cc, subject, body, in_reply_to)
    logger.info("AUDIT support_mail_sent: from=%s to=%s", acc.key, to)
    return storage_service.add_mail(
        "out", msg_id, acc.address, to, subject, body,
        datetime.now(timezone.utc).isoformat(), cc=cc, in_reply_to=in_reply_to, is_read=True,
        mailbox=acc.key,
    )


async def mail_sync_loop() -> None:
    """Фоновый опрос ящика; без настройки MVP_MAIL_* молча ничего не делает."""
    await asyncio.sleep(60)
    while True:
        if mail_configured():
            try:
                n = await sync_inbox()
                if n:
                    logger.info("support mail: новых писем %d", n)
            except Exception as exc:
                logger.warning("support mail sync failed: %s %s", type(exc).__name__, exc)
        await asyncio.sleep(_SYNC_INTERVAL)
