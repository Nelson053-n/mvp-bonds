import json
import logging
from datetime import date
from typing import Any

import httpx
from pydantic import ValidationError

from app.config import settings
from app.models import (
    AddInstrumentInput,
    InstrumentMetrics,
    ValidationResponse,
)
from app.services.portfolio_facts import portfolio_facts
from app.prompts import SYSTEM_PROMPT, VALIDATION_PROMPT, PORTFOLIO_ANALYSIS_PROMPT

logger = logging.getLogger(__name__)

# OpenAI may be unreachable (network/HTTP error) or return malformed JSON.
# These are the recoverable failures we fall back to stub logic on.
_OPENAI_FAILURES = (
    httpx.HTTPStatusError,
    httpx.RequestError,
    json.JSONDecodeError,
    ValidationError,
    KeyError,
    IndexError,
    TypeError,
)


class LLMService:
    def __init__(self) -> None:
        import asyncio
        self.mode = settings.llm_mode.lower()
        self._slots = asyncio.Semaphore(4)

    def _allow_background_call(self) -> bool:
        from app.services.storage_service import storage_service
        return (self.real_ai_available and not self._slots.locked()
                and storage_service.check_rate_limit("ai-enrichment", 3600, 120))

    async def validate_instrument(
        self, payload: AddInstrumentInput
    ) -> ValidationResponse:
        if self._allow_background_call():
            try:
                async with self._slots:
                    return await self._openai_validate(payload)
            except _OPENAI_FAILURES as exc:
                logger.warning(
                    "OpenAI validation failed, falling back to stub: %s", exc
                )
        return self._stub_validate(payload)

    async def generate_comment(self, payload: InstrumentMetrics) -> str:
        if self._allow_background_call():
            try:
                async with self._slots:
                    return await self._openai_comment(payload)
            except _OPENAI_FAILURES as exc:
                logger.warning(
                    "OpenAI comment failed, falling back to stub: %s", exc
                )
        return self._stub_comment(payload)

    @property
    def real_ai_available(self) -> bool:
        """True when a real LLM can be called (Pro deep analysis needs this)."""
        return self.mode == "openai" and bool(settings.openai_api_key)

    async def analyze_portfolio(self, rows: list[dict]) -> dict:
        """Pro-only deep portfolio analysis. Requires a real LLM key.

        Returns {"summary": str, "points": [str]}. When no key is configured,
        returns an 'unavailable' marker so the UI can show a graceful message
        instead of fabricating analysis.
        """
        if not self.real_ai_available:
            return {"available": False, "summary": "", "points": []}
        body = {
            "model": settings.openai_model,
            "messages": [
                {"role": "system", "content": PORTFOLIO_ANALYSIS_PROMPT},
                {"role": "user", "content": json.dumps(portfolio_facts(rows), allow_nan=False)},
            ],
            "temperature": 0.3,
            "response_format": {"type": "json_object"},
        }
        try:
            data = await self._openai_chat(body)
            parsed = self._extract_json(data)
        except _OPENAI_FAILURES as exc:
            logger.warning("OpenAI portfolio analysis failed: %s", exc)
            return {
                "available": False,
                "summary": "AI временно недоступен, попробуйте позже.",
                "points": [],
            }
        return {
            "available": True,
            "summary": str(parsed.get("summary", "")),
            "points": [str(p) for p in parsed.get("points", []) if p],
        }

    def _stub_validate(
        self, payload: AddInstrumentInput
    ) -> ValidationResponse:
        ticker = payload.ticker.strip().upper()
        warnings: list[str] = []

        bond_markers = [
            "ОФЗ",
            "BOND",
            "RU000",
            "SU",
            "-20",
            "20",
            "21",
            "22",
            "23",
            "24",
            "25",
            "26",
            "27",
            "28",
            "29",
            "30",
        ]
        is_bond = any(marker in ticker for marker in bond_markers)
        instrument_type = "bond" if is_bond else "stock"

        if payload.quantity <= 0:
            warnings.append("Количество должно быть больше нуля.")

        if payload.purchase_price is not None and payload.purchase_price <= 0:
            warnings.append("Цена покупки должна быть больше нуля.")

        if instrument_type == "stock" and payload.purchase_price is not None and payload.purchase_price < 1:
            warnings.append("Для акции цена выглядит как доля, а не рубли.")

        return ValidationResponse(
            instrument_type=instrument_type,
            validated=not warnings,
            warnings=warnings,
        )

    def _stub_comment(self, payload: InstrumentMetrics) -> str:
        """Build a factual, deterministic comment without network access."""
        facts: list[str] = []

        if payload.no_market_data:
            facts.append("Рыночные данные недоступны")
        if payload.market_yield is not None:
            facts.append(f"доходность к погашению {self._fmt_metric(payload.market_yield)}%")
        if payload.coupon_rate is not None:
            coupon = f"купон {self._fmt_metric(payload.coupon_rate)}%"
            if payload.coupon_period:
                frequency = max(1, round(365 / payload.coupon_period))
                coupon += f", {self._times_a_year(frequency)}"
            facts.append(coupon)
        if payload.dividend_yield is not None:
            facts.append(f"дивидендная доходность {self._fmt_metric(payload.dividend_yield)}%")
        if payload.company_rating:
            source = f" ({payload.rating_source})" if payload.rating_source else ""
            facts.append(f"рейтинг {payload.company_rating}{source}")
        facts.append(f"доля в портфеле {self._fmt_metric(payload.weight)}%")
        if payload.day_profit is not None:
            facts.append(f"изменение за день {self._fmt_metric(payload.day_profit)} ₽")
        facts.append(f"результат от покупки {self._fmt_metric(payload.profit)} ₽")

        nearest = self._nearest_event(payload)
        if nearest:
            facts.append(nearest)
        return ". ".join(fact[0].upper() + fact[1:] for fact in facts) + "."

    @staticmethod
    def _times_a_year(times: int) -> str:
        """«раз в год» / «раза в год» / «раз в год» — правильная форма по числу."""
        if times % 10 == 1 and times % 100 != 11:
            return f"{times} раз в год"
        if times % 10 in (2, 3, 4) and times % 100 not in (12, 13, 14):
            return f"{times} раза в год"
        return f"{times} раз в год"

    @staticmethod
    def _years_phrase(years: int) -> str:
        """«через 1 год» / «2 года» / «13 лет» — без десятых, по-русски."""
        if years % 10 == 1 and years % 100 != 11:
            return f"{years} год"
        if years % 10 in (2, 3, 4) and years % 100 not in (12, 13, 14):
            return f"{years} года"
        return f"{years} лет"

    @staticmethod
    def _fmt_metric(value: float) -> str:
        """Match the table's ru-RU display: up to two decimal places."""
        text = f"{value:,.2f}".rstrip("0").rstrip(".")
        return text.replace(",", "\N{NO-BREAK SPACE}").replace(".", ",")

    def _nearest_event(self, payload: InstrumentMetrics) -> str | None:
        today = date.today()
        events = (
            ("погашение", payload.maturity_date),
            ("оферта", payload.offer_date),
            ("buyback", payload.buyback_date),
        )
        upcoming = [(event_date, label) for label, event_date in events if event_date and event_date >= today]
        if not upcoming:
            return None
        event_date, label = min(upcoming)
        days = (event_date - today).days
        if days >= 365:
            return f"{label} через {self._years_phrase(round(days / 365.25))} ({event_date:%d-%m-%Y})"
        return f"{label} через {days} дн. ({event_date:%d-%m-%Y})"

    async def _openai_validate(
        self, payload: AddInstrumentInput
    ) -> ValidationResponse:
        body = {
            "model": settings.openai_model,
            "messages": [
                {"role": "system", "content": VALIDATION_PROMPT},
                {
                    "role": "user",
                    "content": json.dumps(
                        {"user_input": payload.model_dump()},
                        ensure_ascii=False,
                    ),
                },
            ],
            "temperature": 0.1,
            "response_format": {"type": "json_object"},
        }
        data = await self._openai_chat(body)
        parsed = self._extract_json(data)
        return ValidationResponse(**parsed)

    async def _openai_comment(self, payload: InstrumentMetrics) -> str:
        body = {
            "model": settings.openai_model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": json.dumps(
                        payload.model_dump(mode="json"),
                        ensure_ascii=False,
                    ),
                },
            ],
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
        }
        data = await self._openai_chat(body)
        parsed = self._extract_json(data)
        return str(parsed.get("comment", ""))

    async def _openai_chat(self, body: dict[str, Any]) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {settings.openai_api_key}",
            "Content-Type": "application/json",
        }
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(
                f"{settings.openai_base_url}/chat/completions",
                headers=headers,
                json=body,
            )
            response.raise_for_status()
            return response.json()

    def _extract_json(self, response: dict[str, Any]) -> dict[str, Any]:
        content = response["choices"][0]["message"]["content"]
        if isinstance(content, list):
            text = "".join(
                part.get("text", "")
                for part in content
                if isinstance(part, dict)
            )
        else:
            text = str(content)
        return json.loads(text)


llm_service = LLMService()
