"""Public reference data and calculations. Links resolve on the host being crawled."""
from datetime import date, datetime, timezone
from decimal import Decimal
from functools import lru_cache
from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Query, Response
from fastapi.openapi.utils import get_openapi
from pydantic import BaseModel

from app.api import bonds
from app.services import ofz_history_service as history
from app.services.bond_purchase import calculate_purchase

PREFIX = "/api/public/v1"
router = APIRouter(prefix=PREFIX, tags=["Публичные облигации"])
IssueCode = Annotated[str, Query(min_length=1, max_length=32, description="Биржевой код SECID или ISIN")]
CleanPrice = Annotated[Decimal, Query(gt=0, le=100000, decimal_places=6, description="Чистая цена, % от номинала")]
Quantity = Annotated[int, Query(ge=1, le=1000000, description="Количество облигаций в штуках")]


class Issue(BaseModel):
    secid: str
    isin: str | None
    name: str
    full_name: str | None
    bond_type: str | None
    bond_subtype: str | None
    currency: str | None
    nominal: float | None
    coupon_rate_pct: float | None
    next_coupon: str | None
    maturity: str | None
    offer_date: str | None
    fetched_at: str | None
    stale: bool
    page: str
    detail: str


class IssueDetail(Issue):
    issuer: str | None
    source: str
    calculator: str
    calculation: str


class ResultPage(BaseModel):
    total: int
    items: list[Issue]
    next: str | None


class Purchase(BaseModel):
    secid: str
    isin: str | None
    name: str
    settlement: date
    quantity: int
    clean_price_pct: str
    currency: str
    face_value: str
    coupon_amount: str
    period_start: date
    period_end: date
    days_elapsed: int
    period_days: int
    clean_per_bond: str
    accrued_per_bond: str
    clean_total: str
    accrued_total: str
    purchase_total: str
    ytm_pct: str | None
    method: str
    ytm_method: str
    fetched_at: str
    stale: bool
    source: str
    page: str
    calculator: str


def _issue(row):
    secid = row["ticker"]
    stamp = row.get("fetched_at")
    stale = not stamp or datetime.now(timezone.utc).timestamp() - datetime.fromisoformat(stamp).timestamp() > bonds.BONDS_CACHE_TTL
    unit = row.get("face_unit")
    return Issue(secid=secid, isin=row.get("isin"), name=row["name"], full_name=row.get("full_name"),
                 bond_type=row.get("bond_type"), bond_subtype=row.get("bond_subtype"),
                 nominal=row.get("native_face_value"), coupon_rate_pct=row.get("coupon_percent"), next_coupon=row.get("next_coupon"),
                 currency="RUB" if unit == "SUR" else unit, maturity=row.get("maturity"),
                 offer_date=row.get("offer_date"), fetched_at=stamp, stale=stale,
                 page=f"/bond/{secid}", detail=f"{PREFIX}/bonds/{secid}")


async def _catalog():
    rows = await bonds._get_bonds_cached()
    if not rows:
        raise HTTPException(503, "Каталог Московской биржи временно недоступен.", headers={"Retry-After":"60"})
    return rows


async def _resolve(code):
    key = code.strip().upper()
    rows = await _catalog()
    for row in rows:
        if key and key in (row["ticker"], row.get("isin")):
            return row
    raise HTTPException(404, "Выпуск с таким ISIN или биржевым кодом отсутствует в каталоге.")


@router.get("/bonds", response_model=ResultPage, summary="Найти выпуск по ISIN, названию или биржевому коду")
async def search_public(response: Response, q: str = Query("", max_length=80), offset: int = Query(0, ge=0),
                        limit: int = Query(25, ge=1, le=100)):
    matches = {}
    for row in await _catalog():
        if bonds.matches_issue(row, q):
            matches.setdefault(row["ticker"], row)
    rows = [matches[key] for key in sorted(matches)]
    end = offset + limit
    params = urlencode({"q": q, "offset": end, "limit": limit})
    response.headers["Cache-Control"] = "public, max-age=60"
    return ResultPage(total=len(rows), items=[_issue(r) for r in rows[offset:end]],
                      next=f"{PREFIX}/bonds?{params}" if end < len(rows) else None)


@router.get("/bonds/{code}", response_model=IssueDetail, summary="Сведения о выпуске и ссылки для расчёта")
async def detail_public(code: str, response: Response):
    item = _issue(await _resolve(code))
    issuer, _ = await history.cached_metadata("issuer", item.secid, history.fetch_issuer)
    response.headers["Cache-Control"] = "public, max-age=60"
    return IssueDetail(**item.model_dump(), issuer=issuer,
                       source=f"https://iss.moex.com/iss/securities/{item.secid}/description.json",
                       calculator=f"/calc/nkd?bond={item.secid}", calculation=f"{PREFIX}/calc/nkd?bond={item.secid}")


async def quote(bond: str, settlement: date, clean_price_pct: Decimal, quantity: int) -> dict:
    row = await _resolve(bond)
    key = row["ticker"]
    schedule, stamp = await history.cached_metadata("bondization", key, history.fetch_bondization)
    if schedule is None:
        raise HTTPException(503, "График выплат временно недоступен.", headers={"Retry-After":"60"})
    try:
        result = calculate_purchase(row, schedule, settlement, clean_price_pct, quantity)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    result["fetched_at"] = datetime.fromtimestamp(stamp, timezone.utc).isoformat(timespec="seconds")
    result["stale"] = datetime.now(timezone.utc).timestamp() - stamp > history.METADATA_TTL
    result["calculator"] = "/calc/nkd?" + urlencode(dict(bond=key, settlement=settlement, clean_price_pct=clean_price_pct, quantity=quantity))
    return result


@router.get("/calc/nkd", response_model=Purchase, summary="НКД и полная сумма покупки на дату расчёта до комиссий")
@router.get("/calc/ytm", response_model=Purchase, summary="Эффективная годовая YTM при полном известном графике выплат")
async def public_calculation(bond: IssueCode, settlement: date, clean_price_pct: CleanPrice, quantity: Quantity = 1):
    """Деньги возвращаются десятичными строками в валюте номинала. При неполных будущих выплатах ytm_pct равен null."""
    return await quote(bond, settlement, clean_price_pct, quantity)


@router.get("/openapi.json", include_in_schema=False)
@lru_cache(maxsize=1)
def public_schema():
    return get_openapi(title="BondAI — публичные облигации и расчёты", version="1.0", routes=router.routes)
