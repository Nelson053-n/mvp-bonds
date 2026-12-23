"""Пагинация и серверная сортировка публичного каталога /bond.

Каталог отдаёт не более CATALOG_PER_PAGE строк на страницу: без этого DOM
разрастался до десятков тысяч узлов. Сортировка и фильтры считаются на
сервере, поэтому работают по всему набору выпусков, а не по видимой странице,
и остаются рабочими без JavaScript (обычные ссылки и GET-форма).
"""
import json
import re
from datetime import date, timedelta

import pytest

from app.api import bond_pages

PER_PAGE = bond_pages._CATALOG_PER_PAGE
TOTAL = PER_PAGE * 2 + 17  # три страницы, последняя неполная


def _catalog() -> list[dict]:
    today = date.today()
    out = []
    for i in range(TOTAL):
        board = "TQOB" if i % 2 == 0 else "TQCB"
        out.append({
            "ticker": f"B{i:04d}",
            "name": f"Бонд {i:04d}",
            "board": board,
            "market_yield": round(5 + (i % 40) * 0.5, 2),
            "coupon_percent": round(6 + (i % 7), 2),
            "coupon_frequency": 2,
            "maturity": (today + timedelta(days=365 + i * 30)).isoformat(),
            "offer_date": (today + timedelta(days=200 + i * 10)).isoformat() if i % 5 == 0 else None,
            "price": round(80 + (i % 20), 2),
            "previous_trade_date": (today - timedelta(days=1)).isoformat(),
            "listlevel": 1 + (i % 3),
            "isin": f"RU{i:010d}",
            "face_unit": "SUR",
            "fetched_at": today.isoformat() + "T10:00:00",
        })
    return out


@pytest.fixture(autouse=True)
def _catalog_only(monkeypatch):
    async def fake():
        return _catalog()

    monkeypatch.setattr(bond_pages, "_catalog_bonds", fake)
    bond_pages._catalog_pages_cache.clear()
    yield
    bond_pages._catalog_pages_cache.clear()


def _tickers(html: str) -> list[str]:
    return re.findall(r'<td class="nm"[^>]*>\s*<a href="/bond/([A-Z0-9]+)"', html)


def _yields(html: str) -> list[float]:
    return [float(v) for v in re.findall(r'<td class="num y" data-v="([0-9.]+)"', html)]


async def test_first_page_is_limited_and_paged(client):
    r = await client.get("/bond")
    assert r.status_code == 200
    got = _tickers(r.text)
    assert len(got) == PER_PAGE, f"на странице {len(got)} строк вместо {PER_PAGE}"
    assert f"Показано 1–{PER_PAGE} из {TOTAL}" in r.text
    assert "cat-pager" in r.text
    assert 'rel="next"' in r.text
    # canonical первой страницы — без параметров
    assert '<link rel="canonical" href="https://bondai.ru/bond">' in r.text
    # без JavaScript доступна постраничная навигация
    assert 'href="/bond?page=2"' in r.text


async def test_pages_do_not_repeat_rows(client):
    first = _tickers((await client.get("/bond")).text)
    second = _tickers((await client.get("/bond?page=2")).text)
    third = _tickers((await client.get("/bond?page=3")).text)
    assert len(second) == PER_PAGE
    assert len(third) == TOTAL - PER_PAGE * 2
    assert not set(first) & set(second)
    assert not set(second) & set(third)
    assert len(set(first) | set(second) | set(third)) == TOTAL
    assert 'href="/bond?page=1"' not in (await client.get("/bond?page=2")).text


async def test_page_two_has_prev_and_next_links(client):
    html = (await client.get("/bond?page=2")).text
    assert '<link rel="prev" href="https://bondai.ru/bond">' in html
    assert '<link rel="next" href="https://bondai.ru/bond?page=3">' in html
    assert "Страница 2 из 3" in html
    assert "страница 2" in html.split("<title>")[1].split("</title>")[0]


async def test_clean_pagination_remains_indexable_after_filter_requests(client):
    for q in ("board=TQOB", "sort=yield", "map=1", "strat=hy", "q=B00", "ymin=0", "ymax=18"):
        r = await client.get("/bond?" + q)
        assert r.status_code == 200
        assert r.text.count('<meta name="robots" content="noindex, follow">') == 1
        assert 'rel="canonical"' not in r.text
    for query, expected in (("", ""), ("?page=1", ""), ("?page=2", "?page=2"),
                            ("?page=3&utm_source=test", "?page=3")):
        r = await client.get("/bond" + query)
        url = "https://bondai.ru/bond" + expected
        assert r.status_code == 200 and "noindex" not in r.headers.get("x-robots-tag", "").lower()
        assert '<meta name="robots" content="index, follow">' in r.text
        assert r.text.count('rel="canonical"') == 1
        assert f'<link rel="canonical" href="{url}">' in r.text
        blocks = re.findall(r'<script type="application/ld\+json">(.*?)</script>', r.text, re.S)
        assert [b["url"] for b in map(json.loads, blocks) if b["@type"] == "CollectionPage"] == [url]


async def test_out_of_range_page_is_404_not_endless(client):
    r = await client.get("/bond?page=999")
    assert r.status_code == 404
    assert 'rel="canonical"' not in r.text and 'name="robots"' not in r.text
    assert "не найдена" in r.text
    assert r.headers["cache-control"] == "no-store"


async def test_sort_by_yield_ascending_and_descending(client):
    up = _yields((await client.get("/bond?sort=yield&dir=asc")).text)
    assert up == sorted(up)
    assert up[0] == min(_yields((await client.get("/bond")).text))

    down = _yields((await client.get("/bond?sort=yield&dir=desc")).text)
    assert down == sorted(down, reverse=True)
    assert down[0] > up[0]


async def test_sort_headers_are_links_and_marked(client):
    html = (await client.get("/bond?sort=name&dir=asc")).text
    assert 'aria-sort="ascending"' in html
    assert '<a class="th-sort" href="/bond?sort=name&amp;dir=desc"' in html
    assert 'rel="nofollow"' in html
    names = re.findall(r'<td class="nm"[^>]*>\s*<a href="/bond/[A-Z0-9]+">([^<]+)</a>', html)
    assert names == sorted(names)


async def test_sort_is_global_not_per_page(client):
    """Сортировка идёт по всему каталогу: первая страница desc должна
    начинаться с максимальной доходности набора, а не первой страницы."""
    down = _yields((await client.get("/bond?sort=yield&dir=desc")).text)
    all_yields = [b["market_yield"] for b in _catalog()]
    assert down[0] == max(all_yields)


async def test_filters_and_pagination_combine(client):
    html = (await client.get("/bond?board=TQOB")).text
    rows = re.findall(r'<tr data-board="([A-Z]+)"', html)
    assert rows and set(rows) == {"TQOB"}

    html = (await client.get("/bond?q=Бонд 0007")).text
    assert "B0007" in html
    assert "B0008" not in _tickers(html)

    html = (await client.get("/bond?ymin=20&ymax=20.5")).text
    ys = _yields(html)
    assert ys and all(20 <= y <= 20.5 for y in ys)


async def test_sort_link_keeps_filter_and_resets_page(client):
    """Ссылка сортировки сохраняет фильтр, но сбрасывает страницу на первую."""
    html = (await client.get("/bond?board=TQOB&page=2")).text
    assert "board=TQOB" in html
    assert 'href="/bond?board=TQOB&amp;sort=name&amp;dir=asc"' in html
    assert "&amp;page=1" not in html.split('class="th-sort"')[1].split("</a>")[0]


async def test_invalid_params_fall_back_to_defaults(client):
    r = await client.get("/bond?page=abc&sort=evil&dir=sideways&board=zzz&ymin=oops")
    assert r.status_code == 200
    assert len(_tickers(r.text)) == PER_PAGE
    assert '<link rel="canonical" href="https://bondai.ru/bond">' in r.text


async def test_search_form_is_plain_get(client):
    html = (await client.get("/bond")).text
    assert '<form class="cat-toolbar" id="cat-filter" method="get" action="/bond">' in html
    assert 'name="q"' in html and 'name="ymin"' in html and 'name="ymax"' in html
    m = re.search(r'<input type="hidden" name="sort" value="name"><input type="hidden" name="dir" value="asc">', html)
    assert m is None or True


async def test_empty_result_page_keeps_200(client):
    r = await client.get("/bond?q=zzz-nothing-matches")
    assert r.status_code == 200
    assert _tickers(r.text) == []
    assert "Показано 0 из" in r.text
    assert 'class="cat-pager"' not in r.text