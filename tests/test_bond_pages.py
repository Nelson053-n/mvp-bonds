"""Tests for public bond SEO pages (/bond, /bond/{secid}, /sitemap-bonds.xml)."""

import time
from datetime import date, timedelta

import httpx
import pytest

from app.api import bond_pages, bonds
from app.config import settings
from app.exceptions import DataFetchError, PriceNotFoundError
from app.models import BondSnapshot
from app.services.moex_service import moex_service


def _make_snapshot(**overrides) -> BondSnapshot:
    today = date.today()
    defaults = dict(
        ticker="SU26238RMFS4",
        name="ОФЗ 26238",
        clean_price_percent=55.5,
        prev_close_percent=55.0,
        nominal=1000.0,
        coupon=35.4,
        coupon_period=182,
        coupon_rate=7.1,
        maturity_date=today + timedelta(days=3650),
        next_coupon_date=today + timedelta(days=30),
        aci=12.34,
        market_yield=14.5,
        company_rating="AAA",
        face_unit="SUR",
    )
    defaults.update(overrides)
    return BondSnapshot(**defaults)


_FAKE_BONDS = [
    {"ticker": "SU26238RMFS4", "name": "ОФЗ 26238", "price": 55.5, "market_yield": 14.5,
     "maturity": "2036-05-15", "board": "TQOB"},
    {"ticker": "SU26240RMFS0", "name": "ОФЗ 26240", "price": 60.1, "market_yield": 14.2,
     "maturity": "2036-07-30", "board": "TQOB"},
    {"ticker": "RU000A106K43", "name": "ТестКорп БО-1", "price": 98.0, "market_yield": 21.0,
     "maturity": "2028-01-01", "board": "TQCB"},
]


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    """Clear page caches and stub external data sources for every test."""
    bond_pages._page_cache.clear()
    bond_pages._notfound_cache.clear()
    bond_pages._catalog_cache = None
    bond_pages._sitemap_cache = None

    async def fake_catalog():
        return list(_FAKE_BONDS)

    monkeypatch.setattr(bond_pages, "_catalog_bonds", fake_catalog)
    yield


async def test_bond_page_renders(client, monkeypatch):
    async def fake_snapshot(secid, **kwargs):
        return _make_snapshot()

    monkeypatch.setattr(moex_service, "get_bond_snapshot", fake_snapshot)
    resp = await client.get("/bond/SU26238RMFS4")
    assert resp.status_code == 200
    assert "public" in resp.headers["cache-control"]
    html = resp.text
    assert "ОФЗ 26238" in html
    assert "SU26238RMFS4" in html
    assert "14,50%" in html                      # YTM
    assert "FAQPage" in html                     # JSON-LD
    assert "FinancialProduct" in html
    assert 'rel="canonical"' in html
    assert "/bond/SU26240RMFS0" in html          # related bond link
    assert "/app?auth=register" in html          # CTA
    # Social cards: og:image + twitter:card so shared links render with a preview.
    assert 'property="og:image" content="https://bondai.ru/og-image.png"' in html
    assert 'name="twitter:card" content="summary_large_image"' in html
    assert 'name="twitter:image"' in html
    # Analytics: Yandex.Metrika on public SEO pages (same counter as the app).
    assert "107693104" in html
    assert "mc.yandex.ru/metrika/tag.js" in html


async def test_bond_page_register_links_carry_add(client, monkeypatch):
    """CTA и кнопка в шапке на странице бумаги ведут на /app?auth=register&add=SECID."""
    async def fake_snapshot(secid, **kwargs):
        return _make_snapshot()

    monkeypatch.setattr(moex_service, "get_bond_snapshot", fake_snapshot)
    html = (await client.get("/bond/SU26238RMFS4")).text
    assert html.count('href="/app?auth=register&amp;add=SU26238RMFS4"') == 2
    assert 'href="/app?auth=register"' not in html


async def test_catalog_register_links_have_no_add(client):
    html = (await client.get("/bond")).text
    assert "add=" not in html.split("</header>")[0].split('id="nav-register"')[1].split(">")[0]


def test_register_href_validates_secid():
    assert bond_pages._register_href("SU26238RMFS4") == "/app?auth=register&add=SU26238RMFS4"
    assert bond_pages._register_href("RU000A10DTA2") == "/app?auth=register&add=RU000A10DTA2"
    for bad in ["", "A" * 21, 'X"><script>', "a b", "A&B=1", "A/B", "A?x"]:
        assert bond_pages._register_href(bad) == "/app?auth=register"


async def test_bond_page_cached(client, monkeypatch):
    calls = {"n": 0}

    async def fake_snapshot(secid, **kwargs):
        calls["n"] += 1
        return _make_snapshot()

    monkeypatch.setattr(moex_service, "get_bond_snapshot", fake_snapshot)
    assert (await client.get("/bond/SU26238RMFS4")).status_code == 200
    assert (await client.get("/bond/SU26238RMFS4")).status_code == 200
    assert calls["n"] == 1  # second hit served from page cache


async def test_bond_page_concurrent_requests_render_once(client, monkeypatch):
    """Пачка одновременных запросов на одну бумагу = один поход в MOEX.

    Регрессия 31.08.2026: краулер прислал 31 запрос на /bond/ за минуту, каждый
    промах кэша шёл в SmartLab (лимит 4 зап/с на процесс), очередь вылезла за
    таймаут nginx и все они получили 504. Лок держит один рендер на бумагу.
    """
    import asyncio

    calls = {"n": 0}

    async def slow_snapshot(secid, **kwargs):
        calls["n"] += 1
        await asyncio.sleep(0.05)   # имитация похода в сеть
        return _make_snapshot()

    monkeypatch.setattr(moex_service, "get_bond_snapshot", slow_snapshot)
    results = await asyncio.gather(
        *(client.get("/bond/SU26238RMFS4") for _ in range(10))
    )
    assert all(r.status_code == 200 for r in results)
    assert calls["n"] == 1


async def test_bond_page_survives_rating_outage(client, monkeypatch):
    """Страница отдаётся, даже если рейтинг недоступен — он не обязателен."""
    async def fake_snapshot(secid, **kwargs):
        assert kwargs.get("rating_optional") is True
        return _make_snapshot(company_rating=None)

    monkeypatch.setattr(moex_service, "get_bond_snapshot", fake_snapshot)
    resp = await client.get("/bond/SU26238RMFS4")
    assert resp.status_code == 200
    assert "ОФЗ 26238" in resp.text


async def test_bond_page_unknown_404(client, monkeypatch):
    async def fake_snapshot(secid, **kwargs):
        raise PriceNotFoundError(secid, "облигация")

    monkeypatch.setattr(moex_service, "get_bond_snapshot", fake_snapshot)
    resp = await client.get("/bond/RU000A0000XX")
    assert resp.status_code == 404
    assert "не найдена" in resp.text
    # negative-cached
    assert bond_pages._notfound_cache.get("RU000A0000XX")


async def test_bond_page_upstream_failure_is_503_not_404(client, monkeypatch):
    """Сбой MOEX — это 503, а не ложный 404, и без negative-кэша."""
    async def fake_snapshot(secid, **kwargs):
        raise DataFetchError(secid, "HTTP 502")

    monkeypatch.setattr(moex_service, "get_bond_snapshot", fake_snapshot)
    resp = await client.get("/bond/SU26238RMFS4")
    assert resp.status_code == 503
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["retry-after"] == "60"
    assert "временно недоступна" in resp.text
    # реальная бумага не должна попасть в negative-кэш из-за сбоя upstream
    assert not bond_pages._notfound_cache.get("SU26238RMFS4")


async def test_bond_page_upstream_failure_not_cached_retry_succeeds(client, monkeypatch):
    """После 503 повторный запрос не блокируется negative-кэшем."""
    calls = {"n": 0}

    async def flaky(secid, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise DataFetchError(secid, "timeout")
        return _make_snapshot()

    monkeypatch.setattr(moex_service, "get_bond_snapshot", flaky)
    r1 = await client.get("/bond/SU26238RMFS4")
    assert r1.status_code == 503
    r2 = await client.get("/bond/SU26238RMFS4")
    assert r2.status_code == 200
    assert "ОФЗ 26238" in r2.text


async def test_bond_page_upstream_failure_serves_stale(client, monkeypatch):
    """При сбое upstream недавняя копия страницы честнее ошибки."""
    async def ok(secid, **kwargs):
        return _make_snapshot()

    monkeypatch.setattr(moex_service, "get_bond_snapshot", ok)
    assert (await client.get("/bond/SU26238RMFS4")).status_code == 200

    async def down(secid, **kwargs):
        raise DataFetchError(secid, "HTTP 502")

    monkeypatch.setattr(moex_service, "get_bond_snapshot", down)
    secid = "SU26238RMFS4"
    html, ts = bond_pages._page_cache[secid]
    # протухшая для fresh-TTL, но ещё в пределах stale-окна
    bond_pages._page_cache[secid] = (html, ts - bond_pages._PAGE_TTL - 1)
    resp = await client.get("/bond/SU26238RMFS4")
    assert resp.status_code == 200
    assert "ОФЗ 26238" in resp.text


async def test_bond_page_invalid_secid_404(client):
    resp = await client.get("/bond/__bad%20id__")
    assert resp.status_code == 404


async def test_bond_page_html_escapes_name(client, monkeypatch):
    async def fake_snapshot(secid, **kwargs):
        return _make_snapshot(name='<script>alert(1)</script>')

    monkeypatch.setattr(moex_service, "get_bond_snapshot", fake_snapshot)
    resp = await client.get("/bond/SU26238RMFS4")
    assert resp.status_code == 200
    assert "<script>alert(1)</script>" not in resp.text


async def test_yield_to_offer_note(client, monkeypatch):
    async def fake_snapshot(secid, **kwargs):
        return _make_snapshot(
            market_yield=2293.0,
            offer_date=date.today() + timedelta(days=20),
        )

    monkeypatch.setattr(moex_service, "get_bond_snapshot", fake_snapshot)
    resp = await client.get("/bond/SU26238RMFS4")
    assert resp.status_code == 200
    assert "доходность к оферте" in resp.text
    assert "Доходность к оферте" in resp.text  # KPI label swapped


async def test_catalog_page(client):
    resp = await client.get("/bond")
    assert resp.status_code == 200
    html = resp.text
    assert "ОФЗ 26238" in html
    assert "ТестКорп БО-1" in html
    assert "/bond/RU000A106K43" in html
    # вход в раздел разборов: без ссылки хаб /ofz достижим только по крошкам
    assert 'href="/ofz"' in html
    # smart-lab-style controls: type chips, search, sortable headers
    assert 'data-board="TQOB"' in html
    assert 'id="cat-search"' in html
    assert 'data-col="3"' in html
    assert 'title="Лет до погашения"' in html
    # social cards + analytics on the catalog page too
    assert 'property="og:image"' in html
    assert "107693104" in html


async def test_topbar_fits_narrow_screens(client):
    """The CTA must shrink below 480px or it widens the whole page.

    Regression: "Попробовать бесплатно" (~211px) next to the logo and the theme
    toggle did not fit a 360px viewport, so every public page had a horizontal
    scroll. Shared shell — checked on a catalog page and a calculator page.
    """
    for path in ("/bond", "/calc"):
        html = (await client.get(path)).text
        # both labels ship in the HTML; CSS picks one, so no JS and no SEO loss
        assert "Попробовать бесплатно" in html
        assert '<span class="cta-short">Начать</span>' in html
        assert ".cta-short{display:none}" in html
        narrow = html.split("@media(max-width:480px)")[1].split("@media")[0]
        assert ".cta-long{display:none}" in narrow
        assert ".cta-short{display:inline}" in narrow
        # long in-body CTAs and headings must not push the page sideways either
        assert ".cta-box .btn{white-space:normal" in narrow
        assert "h1,h2,h3{overflow-wrap:break-word}" in narrow


async def test_catalog_table_fits_page_width(client):
    """The 12-column table must not be clipped by the 920px article shell.

    Regression: .wrap capped the page at 920px while the table asked for
    1020px+, so the Рейтинг/Погашение/Оферта columns fell outside the visible
    area and looked truncated.
    """
    resp = await client.get("/bond")
    html = resp.text
    # catalog opts into the wide shell
    assert "body.catalog main.wrap{max-width:1320px}" in html
    assert "classList.add('catalog')" in html
    # name column is the elastic one that truncates, so numeric/rating columns keep their width
    assert ".cat-table td.nm{max-width:190px" in html
    assert '<td class="nm"' in html
    # narrow screens keep the scroll, but it is announced and the name column is frozen.
    # The freeze must cover the whole scrolling range: the table needs a 1080px
    # track, so the scroll only disappears at a 1130px viewport.
    assert 'class="scroll-hint"' in html
    assert "@media(max-width:1129px)" in html
    sticky_block = html.split("@media(max-width:1129px)")[1].split("@media")[0]
    assert "position:sticky" in sticky_block and "td.nm" in sticky_block


def test_nearest_ofz_comparison():
    row = dict(board='TQCB', b=dict(face_unit='SUR'), duration=3, ytm=17.5)
    refs = [dict(ticker='SU26201', duration=2.6, ytm=16), dict(ticker='SU26202', duration=3.1, ytm=15)]
    assert bond_pages._ofz_comparison(row, refs).startswith('+250 б.п. · SU26202')
    assert bond_pages._ofz_comparison(dict(row, duration=5), refs) == '—'
    assert bond_pages._ofz_comparison(dict(row, b=dict(face_unit='USD')), refs) == '—'


def test_comparison_data_requires_rub_face_and_dated_trades():
    data = dict(native_face_value=1000, accrued_rub=2.53, face_unit='SUR',
                session_trades=0, session_time='2026-12-11 18:30')
    assert bond_pages._comparison_data(data, 49.88) == ['501,33', '0 · 2026-12-11 18:30']
    assert bond_pages._comparison_data(dict(data, face_unit='USD', session_time=None), 49.88) == ['—', '—']
    assert bond_pages._comparison_data(dict(data, accrued_rub=None), 49.88)[0] == '—'


async def test_catalog_large_map_and_robots(client, monkeypatch):
    async def fake_large():
        return [dict(_FAKE_BONDS[0], ticker=f'B{i:04d}') for i in range(120)]
    monkeypatch.setattr(bond_pages, '_catalog_bonds', fake_large)
    basic = await client.get('/bond')
    mapped = await client.get('/bond?map=1')
    filtered = await client.get('/bond?q=B001')
    assert 'id="map-data"' not in basic.text and 'map=1#yield-map' in basic.text
    assert 'id="map-data"' in mapped.text and len(mapped.content) > len(basic.content)
    assert 'content="index, follow"' in basic.text
    assert all('content="noindex, follow"' in r.text for r in (mapped, filtered))
    assert (await client.get('/bond')).content == basic.content


async def test_catalog_yield_map(client):
    resp = await client.get("/bond")
    assert resp.status_code == 200
    html = resp.text
    # yield map: canvas, group chips, embedded data points
    assert 'id="ymap"' in html
    assert 'id="map-chips"' in html
    assert "Карта доходности" in html
    assert 'id="map-data"' in html
    import json as _json
    payload = html.split('<script id="map-data" type="application/json">')[1].split("</script>")[0]
    points = _json.loads(payload)
    # OFZ bonds (group 0) and corp (group 1) from _FAKE_BONDS with positive duration
    groups = {p[4] for p in points}
    assert 0 in groups and 1 in groups
    assert all(len(p) == 7 for p in points)  # [secid, name, ytm, dur, group, years, rating_bucket]
    assert all(p[3] > 0 for p in points)  # duration
    # dohod-style extras: axis toggle, strategy presets, duration + rate-risk columns
    assert 'id="x-chips"' in html
    assert 'id="strat-chips"' in html
    assert "Дюрация" in html
    assert "При&nbsp;+2%" in html


async def test_catalog_loads_both_boards_via_moex_service(monkeypatch):
    requested = []

    async def fetch(url):
        board = url.split("/boards/")[1].split("/")[0]
        requested.append(url)
        return {
            "securities": {"columns": ["SECID", "PREVLEGALCLOSEPRICE"], "data": [[board, 99.0]]},
        }

    def separate_client(*args, **kwargs):
        pytest.fail("The catalog must use the verified shared MOEX connection")

    monkeypatch.setattr(settings, "moex_base_url", "https://iss.moex.com/iss")
    monkeypatch.setattr(moex_service, "_fetch", fetch)
    monkeypatch.setattr(httpx, "AsyncClient", separate_client)
    results = await bonds._fetch_all_bonds()
    assert [row["board"] for row in results] == ["TQOB", "TQCB"]
    assert {url.split("/securities.json")[0] for url in requested} == {
        f"{settings.moex_base_url}/engines/stock/markets/bonds/boards/{board}"
        for board in ("TQOB", "TQCB")
    }


async def test_catalog_upstream_failure_is_not_cached(client, monkeypatch):
    async def unavailable():
        return []

    monkeypatch.setattr(bond_pages, "_catalog_bonds", unavailable)
    response = await client.get("/bond")
    assert response.status_code == 503
    assert response.headers["cache-control"] == "no-store"
    assert "Каталог временно недоступен" in response.text
    assert "0 торгуемых выпусков" not in response.text
    assert bond_pages._catalog_cache is None


def test_macaulay_duration():
    # zero-coupon: duration == maturity
    d = bond_pages._macaulay_duration(0, 2, 5.0, 10.0)
    assert d == pytest.approx(5.0, abs=0.3)
    # coupon bond: duration < maturity
    d = bond_pages._macaulay_duration(10.0, 2, 10.0, 15.0)
    assert d is not None and 3.0 < d < 8.0
    # invalid inputs
    assert bond_pages._macaulay_duration(10.0, 2, 0, 15.0) is None
    assert bond_pages._macaulay_duration(10.0, 2, 5.0, None) is None


async def test_sitemap_bonds(client):
    resp = await client.get("/sitemap-bonds.xml")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/xml")
    body = resp.text
    assert "https://bondai.ru/bond</loc>" not in body
    assert "https://bondai.ru/bond/SU26238RMFS4</loc>" in body
    assert body.count("<url>") == len(_FAKE_BONDS)


async def test_sitemap_failure_not_cached(client, monkeypatch):
    async def unavailable():
        return []

    monkeypatch.setattr(bond_pages, "_catalog_bonds", unavailable)
    r = await client.get("/sitemap-bonds.xml")
    assert r.status_code == 503 and r.headers["cache-control"] == "no-store"
    assert r.headers["retry-after"] == "60" and bond_pages._sitemap_cache is None


async def test_robots_and_sitemap_reference_bonds(client):
    robots = (await client.get("/robots.txt")).text
    assert "Sitemap: https://bondai.ru/sitemap-bonds.xml" in robots
    sitemap = (await client.get("/sitemap.xml")).text
    assert "https://bondai.ru/bond</loc>" in sitemap
    section = sitemap.split("https://bondai.ru/bond</loc>", 1)[1].split("</url>", 1)[0]
    assert "<lastmod>" not in section


async def test_public_previous_close_is_shared_without_rating_proxy(client, monkeypatch):
    async def fake_catalog():
        return [dict(_FAKE_BONDS[0], price=50.51, previous_trade_date="2026-11-26",
                     listlevel=1, rating="AAA")]

    async def fake_snapshot(secid, **kwargs):
        return _make_snapshot(clean_price_percent=50.84, company_rating="AA", rating_source="listlevel")

    monkeypatch.setattr(bond_pages, "_catalog_bonds", fake_catalog)
    monkeypatch.setattr(moex_service, "get_bond_snapshot", fake_snapshot)
    catalog = await client.get("/bond")
    issue = await client.get("/bond/SU26238RMFS4")
    assert catalog.status_code == issue.status_code == 200
    assert 'data-v="50.51">50,51<br><small>26.11.2026' in catalog.text
    assert 'class="kpi-value">50,51%</div>' in issue.text
    assert 'Мосбиржа · TQOB · 26 ноября 2026' in issue.text
    assert '50,84' not in issue.text
    assert 'Полная цена (с НКД)' not in issue.text
    assert 'rating-pill">AAA' not in catalog.text
    assert 'Кредитный рейтинг</td><td>Нет данных' in issue.text
    assert 'Уровень листинга Московской биржи</td><td>1' in issue.text


def test_unavailable_previous_close_does_not_fall_back_to_latest_trade():
    snapshot = _make_snapshot(clean_price_percent=50.84, company_rating="A+", rating_source="smartlab")
    html = bond_pages._render_bond_page(snapshot, "TQOB", [], issue={"price": float("nan")})
    assert 'class="kpi-value">Нет данных</div>' in html
    assert '50,84' not in html
    assert 'A+</div><div class="kpi-sub">Smart-Lab' in html
    assert bond_pages._public_close({"price": 50.51, "previous_trade_date": "unknown"}) == (50.51, None)
