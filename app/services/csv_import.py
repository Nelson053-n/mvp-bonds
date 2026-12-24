"""Bound work before any writes to a portfolio."""
import csv
import io
from fastapi import HTTPException

from app.services.storage_service import storage_service


def csv_text(value: str) -> str:
    """Keep spreadsheet applications from evaluating user-supplied text."""
    for char in value or "":
        if char.isspace() or ord(char) < 32 or char in "\ufeff\u200b":
            continue
        if char in "=+-@＝＋－＠":
            return "'" + value
        break
    return value


def bounded_rows(text: str, uid: int) -> list[dict]:
    if not storage_service.check_rate_limit(f"csv:{uid}", 60, 3):
        raise HTTPException(429, "Повторите импорт через минуту")
    rows = {}
    try:
        for number, row in enumerate(csv.DictReader(io.StringIO(text)), 1):
            if number > 500:
                raise HTTPException(413, "В одном файле допускается до 500 строк")
            if None in row or any(v is None or len(v) > 256 for v in row.values()):
                raise HTTPException(400, f"Проверьте поля строки {number + 1}")
            key = (row.get("portfolio_name", "").strip(), row.get("ticker", "").strip().upper(),
                   row.get("instrument_type", "").strip().lower())
            if key in rows:
                raise HTTPException(400, f"Повтор бумаги в строке {number + 1}")
            rows[key] = row
    except csv.Error as exc:
        raise HTTPException(400, "Ошибка чтения CSV") from exc
    return list(rows.values())
