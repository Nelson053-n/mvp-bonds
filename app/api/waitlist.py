"""Waitlist router for Pro plan email collection."""

import json
import re
import sqlite3

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.services.storage_service import storage_service

router = APIRouter()

_EMAIL_RE = re.compile(r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$')


@router.post("/waitlist")
async def join_waitlist(request: Request):
    """Public endpoint: add email to Pro waitlist."""
    ip = request.client.host if request.client else "unknown"
    if not storage_service.check_rate_limit(f"waitlist:{ip}", 3600, 10) or not storage_service.check_rate_limit("waitlist-global", 3600, 200):
        return JSONResponse(status_code=429, content={"detail": "Повторите позже"})
    length = request.headers.get("content-length")
    if length and (not length.isascii() or not length.isdigit() or len(length) > 10 or int(length) > 2048):
        return JSONResponse(status_code=413, content={"detail": "Слишком большой запрос"})
    raw = bytearray()
    async for block in request.stream():
        if len(raw) + len(block) > 2048:
            return JSONResponse(status_code=413, content={"detail": "Слишком большой запрос"})
        raw.extend(block)
    try:
        body = json.loads(raw)
    except Exception:
        return JSONResponse(status_code=400, content={"detail": "Неверный формат запроса"})

    if not isinstance(body, dict) or not isinstance(body.get("email"), str) or len(body["email"]) > 254:
        return JSONResponse(status_code=422, content={"detail": "Укажите корректный email"})
    email = body["email"].strip().lower()
    if not email or not _EMAIL_RE.match(email):
        return JSONResponse(status_code=422, content={"detail": "Укажите корректный email"})
    if len(email) > 254:
        return JSONResponse(status_code=422, content={"detail": "Email слишком длинный"})

    try:
        storage_service.add_waitlist_email(email)
    except OverflowError:
        return JSONResponse(status_code=503, content={"detail": "Список заполнен"})
    except sqlite3.IntegrityError:
        return JSONResponse(status_code=200, content={"ok": True, "message": "Вы уже в списке ожидания!"})

    return JSONResponse(status_code=201, content={"ok": True, "message": "Вы в списке ожидания!"})
