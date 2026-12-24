"""Встроенный почтовый клиент админки: ящик поддержки (входящие, исходящие, ответ)."""
import logging
import re

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.api.deps import get_admin_user
from app.services import mail_client
from app.services.storage_service import storage_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/mail", tags=["admin-mail"])

_ADDR_RE = re.compile(r"^[^\s@<>,;]+@[^\s@<>,;]+\.[^\s@<>,;]+$")
_SEND_LIMIT_PER_HOUR = 30


def _addresses(raw: str, field: str) -> str:
    """Список адресов через запятую; перевод строки в адресе — подмена заголовков."""
    items = [a.strip() for a in raw.split(",") if a.strip()]
    if not items or len(items) > 5 or not all(_ADDR_RE.match(a) for a in items):
        raise HTTPException(status_code=400, detail=f"Некорректный адрес в поле «{field}»")
    return ", ".join(items)


class SendPayload(BaseModel):
    mailbox: str = Field(default="support", pattern="^(support|alert)$")
    to: str = Field(max_length=500)
    cc: str = Field(default="", max_length=500)
    subject: str = Field(min_length=1, max_length=300)
    body: str = Field(min_length=1, max_length=20000)
    reply_to_id: int | None = None


class ReadPayload(BaseModel):
    read: bool


@router.get("/status")
async def mail_status(admin: dict = Depends(get_admin_user)) -> dict:
    boxes = [{"key": a.key, "address": a.address} for a in mail_client.accounts()]
    return {"configured": mail_client.mail_configured(),
            "address": boxes[0]["address"] if boxes else "",
            "accounts": boxes, "capacity": storage_service.mail_capacity(),
            "unread": storage_service.count_unread_mail()}


@router.get("")
async def list_mail(direction: str = Query("in", pattern="^(in|out)$"),
                    limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                    archived: bool = False,
                    mailbox: str | None = Query(None, pattern="^(support|alert)$"),
                    admin: dict = Depends(get_admin_user)) -> dict:
    return {"unread": storage_service.count_unread_mail(mailbox),
            "capacity": storage_service.mail_capacity(),
            "items": storage_service.list_mail(direction, limit, offset, mailbox, archived)}


@router.post("/sync")
async def sync_now(admin: dict = Depends(get_admin_user)) -> dict:
    if not mail_client.mail_configured():
        raise HTTPException(status_code=409, detail="Почтовый ящик поддержки не настроен")
    try:
        added = await mail_client.sync_inbox()
    except Exception as exc:
        logger.warning("support mail manual sync failed: %s %s", type(exc).__name__, exc)
        raise HTTPException(status_code=502, detail="Не удалось связаться с почтовым сервером")
    return {"added": added, "unread": storage_service.count_unread_mail(),
            "capacity": storage_service.mail_capacity()}


@router.post("/send")
async def send(payload: SendPayload, admin: dict = Depends(get_admin_user)) -> dict:
    if not mail_client.mail_configured():
        raise HTTPException(status_code=409, detail="Почтовый ящик поддержки не настроен")
    to = _addresses(payload.to, "Кому")
    cc = _addresses(payload.cc, "Копия") if payload.cc.strip() else ""
    subject = payload.subject.strip()
    if "\r" in subject or "\n" in subject:
        raise HTTPException(status_code=400, detail="Тема не может содержать переводы строки")
    if not storage_service.check_rate_limit(f"admin_mail:{admin['sub']}", 3600, _SEND_LIMIT_PER_HOUR):
        raise HTTPException(status_code=429, detail="Слишком много писем за час")
    in_reply_to, mailbox = None, payload.mailbox
    if payload.reply_to_id is not None:
        orig = storage_service.get_mail(payload.reply_to_id)
        if orig is None:
            raise HTTPException(status_code=404, detail="Исходное письмо не найдено")
        in_reply_to = orig["msg_id"]
        # Отвечаем с того ящика, куда письмо пришло: иначе адрес отправителя
        # не совпадёт с аутентифицированным, и Beget отклонит отправку.
        mailbox = orig.get("mailbox") or mailbox
    try:
        mail_id = await mail_client.send_mail(to, subject, payload.body, cc, in_reply_to, mailbox)
    except Exception as exc:
        logger.warning("support mail send failed: %s %s", type(exc).__name__, exc)
        raise HTTPException(status_code=502, detail="Письмо не отправлено: ошибка почтового сервера")
    if payload.reply_to_id is not None:
        storage_service.set_mail_answered(payload.reply_to_id)
    return {"ok": True, "id": mail_id}


@router.get("/{mail_id}")
async def get_mail(mail_id: int, admin: dict = Depends(get_admin_user)) -> dict:
    m = storage_service.get_mail(mail_id)
    if m is None:
        raise HTTPException(status_code=404, detail="Письмо не найдено")
    return m


@router.patch("/{mail_id}")
async def mark_read(mail_id: int, payload: ReadPayload, admin: dict = Depends(get_admin_user)) -> dict:
    if not storage_service.set_mail_read(mail_id, payload.read):
        raise HTTPException(status_code=404, detail="Письмо не найдено")
    return {"ok": True, "unread": storage_service.count_unread_mail()}


@router.delete("/{mail_id}")
async def delete_mail(mail_id: int, admin: dict = Depends(get_admin_user)) -> dict:
    """Удаляет письмо из админки. На почтовом сервере письмо остаётся; назад оно не вернётся —
    синхронизация берёт только письма новее уже полученных."""
    if not storage_service.delete_mail(mail_id):
        raise HTTPException(status_code=404, detail="Письмо не найдено")
    logger.info("AUDIT support_mail_deleted: id=%d", mail_id)
    return {"ok": True, "unread": storage_service.count_unread_mail()}
