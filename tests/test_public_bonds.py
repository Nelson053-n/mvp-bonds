from decimal import Decimal
from urllib import robotparser

import pytest

from app.api import bonds
from app.services import ofz_history_service


SECID, ISIN = "SU26248RMFS3", "RU000A108EH4"
PARAMS = {"bond": ISIN, "settlement": "2026-11-25", "clean_price_pct": "95", "quantity": 10}


@pytest.fixture
def issue(monkeypatch):
    row = dict(ticker=SECID, isin=ISIN, name="ОФЗ 26248", full_name="ОФЗ-ПД 26248",
               maturity="2026-12-02", board="TQOB", face_unit="SUR", coupon_percent=12.25,
               price=80, market_yield=None, native_face_value=1000, bond_type="Фиксированный купон")
    schedule = {
        "coupons": [dict(date="2026-12-02", startdate="2026-06-03", value=61.08,
                         facevalue=1000, faceunit="RUB")],
        "amortizations": [dict(date="2026-12-02", value=1000)],
        "offers": [], "complete": True,
    }

    async def catalog():
        return [row]

    async def payments(secid):
        assert secid == SECID
        return schedule

    monkeypatch.setattr(bonds, "_get_bonds_cached", catalog)
    monkeypatch.setattr(ofz_history_service, "fetch_bondization", payments)
    ofz_history_service._meta_cache.clear()
    yield row, schedule
    ofz_history_service._meta_cache.clear()


async def test_agent_finds_issue_and_reproduces_site_total(client, issue):
    from re import search
    schema = (await client.get("/api/public/v1/openapi.json")).json()
    assert schema["paths"] and all(p.startswith("/api/public/v1/") for p in schema["paths"])
    for query in (ISIN.lower(), SECID, "ОФЗ 26248", "офз-пд 26248"):
        data = (await client.get("/api/public/v1/bonds", params={"q":query})).json()
        assert data["total"] == 1 and data["items"][0]["isin"] == ISIN
        assert data["items"][0]["secid"] == SECID
    assert (await client.get("/bonds/search", params={"q":ISIN})).json()[0]["ticker"] == SECID
    alias = await client.get(f"/bond/{ISIN}", follow_redirects=False)
    assert alias.status_code == 308 and alias.headers["location"] == f"/bond/{SECID}"
    quote = await client.get("/api/public/v1/calc/nkd", params=PARAMS)
    assert quote.status_code == 200
    data = quote.json()
    assert (data["days_elapsed"], data["period_days"]) == (175, 182)
    assert data["accrued_per_bond"] == "58.73"
    assert data["purchase_total"] == "10087.30"
    html = await client.get("/calc/nkd", params=PARAMS)
    assert html.status_code == 200
    assert search(r'<output id="purchase-total"[^>]*>10 087,30 ₽</output>', html.text)
    assert "/api/public/v1/bonds" in (await client.get("/llms.txt")).text


async def test_boundaries_and_incomplete_flows(client, issue):
    row, schedule = issue
    params = dict(PARAMS, settlement="2026-06-03")
    data = (await client.get("/api/public/v1/calc/nkd", params=params)).json()
    assert data["accrued_per_bond"] == "0.00"
    assert Decimal(data["ytm_pct"]) > 0
    premium = (await client.get("/api/public/v1/calc/ytm", params=dict(params, clean_price_pct="120"))).json()
    assert Decimal(premium["ytm_pct"]) < 0
    schedule["complete"] = False
    assert (await client.get("/api/public/v1/calc/nkd", params=params)).json()["ytm_pct"] is None
    schedule["coupons"][0]["value"] = None
    assert (await client.get("/api/public/v1/calc/nkd", params=PARAMS)).status_code == 422
    assert (await client.get("/api/public/v1/calc/nkd", params=dict(PARAMS, settlement=row["maturity"]))).status_code == 422
    assert (await client.get("/api/public/v1/calc/nkd", params=dict(PARAMS, quantity=0))).status_code == 422
    assert (await client.get("/api/public/v1/bonds/UNKNOWN")).status_code == 404


async def test_zero_yield_and_crawler_scope(client, monkeypatch):
    async def board(url):
        assert "ISIN" in url
        return {"securities":{"columns":["SECID","ISIN","SHORTNAME","PREVLEGALCLOSEPRICE","COUPONPERCENT"],
                              "data":[[SECID,ISIN,"ОФЗ",95,12.25],["TEST2","TEST2","Тест",100,5]]},
                "marketdata":{"columns":["SECID","YIELD"],"data":[[SECID,None],["TEST2",0]]}}
    monkeypatch.setattr(bonds.moex_service, "_fetch", board)
    rows = await bonds._fetch_board("TQOB")
    assert [r["market_yield"] for r in rows] == [None, 0]
    robots = robotparser.RobotFileParser()
    robots.parse((await client.get("/robots.txt")).text.splitlines())
    for name in ("ClaudeBot","GPTBot","ExampleAgent"):
        assert robots.can_fetch(name,"/api/public/v1/bonds")
        assert not robots.can_fetch(name,"/portfolios/1")


async def test_missing_or_stale_data_is_explicit(client, issue, monkeypatch):
    from time import time

    _, schedule = issue
    async def offline(secid):
        raise TimeoutError
    monkeypatch.setattr(ofz_history_service, "fetch_bondization", offline)
    response = await client.get("/api/public/v1/calc/nkd", params=PARAMS)
    assert response.status_code == 503 and response.headers["Retry-After"] == "60"
    fetched = time() - ofz_history_service.METADATA_TTL - 1
    ofz_history_service._meta_cache["bondization", SECID] = (schedule, fetched)
    result = (await client.get("/api/public/v1/calc/nkd", params=PARAMS)).json()
    assert result["stale"] is True and result["purchase_total"] == "10087.30"


async def test_schedule_without_cursor_reads_the_next_page(monkeypatch):
    from datetime import date, timedelta
    from urllib.parse import parse_qs, urlparse

    dates = [(date(2026, 1, 1) + timedelta(days=i)).isoformat() for i in range(101)]
    async def source(url):
        start = int(parse_qs(urlparse(url).query).get("start", ["0"])[0])
        return {"coupons":{"columns":["coupondate"],"data":[[d] for d in dates[start:start+100]]},
                "offers":{"columns":[],"data":[]}, "amortizations":{"columns":[],"data":[]}}
    monkeypatch.setattr(bonds.moex_service, "_fetch", source)
    schedule = await ofz_history_service.fetch_bondization(SECID)
    assert schedule["complete"] is True
    assert [c["date"] for c in schedule["coupons"]] == dates
