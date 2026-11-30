"""Доходность в каталоге подписана горизонтом и помечена для проблемных бумаг.

MOEX приводит доходность к ближайшему событию (оферта или погашение). При
глубоком дисконте и коротком сроке получаются тысячи процентов, и без подписи
их принимают за ожидаемый доход. Тест фиксирует: горизонт подписан, выбросы
помечены, обычные бумаги — без пометки, разметка строки не поехала.
"""
import re
from datetime import date, timedelta

import pytest

from app.api import bond_pages


def _bond(ticker: str, name: str, price: float, ytm: float, *, maturity_days: int = 1200,
          offer_days: int | None = None) -> dict:
    today = date.today()
    return {
        "ticker": ticker, "name": name, "board": "TQCB",
        "market_yield": ytm,
        "coupon_percent": 12.0, "coupon_frequency": 2,
        "maturity": (today + timedelta(days=maturity_days)).isoformat(),
        "offer_date": (today + timedelta(days=offer_days)).isoformat() if offer_days else None,
        "price": price, "previous_trade_date": (today - timedelta(days=1)).isoformat(),
        "listlevel": 3, "isin": ticker, "face_unit": "SUR",
        "fetched_at": today.isoformat() + "T10:00:00",
    }


@pytest.fixture(autouse=True)
def _catalog(monkeypatch):
    rows = [
        _bond("NORMAL01", "Обычная бумага", 99.5, 14.2, maturity_days=1500),
        _bond("DISTP001", "Дисконтная бумага", 12.4, 6166.86, maturity_days=204),
        _bond("OFFER001", "С офертой", 51.49, 2435.57, maturity_days=430, offer_days=73),
        _bond("HIGHLY01", "Высокая доходность", 95.0, 150.0, maturity_days=900),
        # Длинная ОФЗ с низким купоном: цена 55% — это норма, не признак дефолта.
        _bond("LOWCP001", "Длинная ОФЗ", 55.0, 16.5, maturity_days=3800),
    ]

    async def fake():
        return rows

    monkeypatch.setattr(bond_pages, "_catalog_bonds", fake)
    bond_pages._catalog_pages_cache.clear()
    yield
    bond_pages._catalog_pages_cache.clear()


async def _html(client) -> str:
    r = await client.get("/bond")
    assert r.status_code == 200
    return r.text


def _yield_cell(html: str, ticker: str) -> str:
    """Содержимое ячейки «Доходн. %» для строки с указанным тикером."""
    row = re.search(r"<tr\b[^>]*>(?:(?!</tr>).)*?/bond/" + ticker + r"(?:(?!</tr>).)*?</tr>",
                    html, re.S)
    assert row, f"нет строки {ticker}"
    cells = re.findall(r"<td\b[^>]*>(.*?)</td>", row.group(), re.S)
    return cells[4]


async def test_yield_shows_its_horizon(client):
    html = await _html(client)
    normal = _yield_cell(html, "NORMAL01")
    assert "yl-h" in normal, "под доходностью нет горизонта"
    assert "погашение" in normal, "для бумаги без оферты горизонт должен быть погашением"
    # дата погашения совпадает с колонкой «Погашение»
    mat = (date.today() + timedelta(days=1500))
    assert f"{mat.day:02d}.{mat.month:02d}.{mat.year}" in normal


async def test_horizon_prefers_nearer_offer(client):
    offer = _yield_cell(await _html(client), "OFFER001")
    assert "оферта" in offer, "оферта ближе погашения — горизонт должен быть по ней"
    off = (date.today() + timedelta(days=73))
    assert f"{off.day:02d}.{off.month:02d}.{off.year}" in offer
    assert 'title="Доходность приведена к ближайшему событию' in offer
    assert "через 73 дн." in offer


async def test_discount_marker_on_deep_discount(client):
    html = await _html(client)
    assert "дисконт" in _yield_cell(html, "DISTP001"), "глубокий дисконт не помечен"
    assert "дисконт" in _yield_cell(html, "DISTP001")
    assert "yl-badge" in _yield_cell(html, "DISTP001")
    # пояснение: цифра — не ожидаемый доход
    assert "только если эмитент расплатится" in _yield_cell(html, "DISTP001")


async def test_discount_marker_on_extreme_yield(client):
    cell = _yield_cell(await _html(client), "HIGHLY01")
    assert "дисконт" in cell, "доходность выше 100% должна быть помечена"


async def test_normal_bond_has_no_marker(client):
    normal = _yield_cell(await _html(client), "NORMAL01")
    assert "дисконт" not in normal, "обычная бумага помечена как дисконт"
    assert "yl-badge" not in normal


async def test_low_coupon_ofz_below_par_is_not_marked(client):
    """Длинная ОФЗ с низким купоном торгуется по 55% — это не «дисконт-риск»."""
    cell = _yield_cell(await _html(client), "LOWCP001")
    assert "yl-badge" not in cell, "нормальная ОФЗ с ценой ниже номинала помечена как проблемная"
    assert "yl-h" in cell, "горизонт всё равно должен быть подписан"


async def test_marker_does_not_break_row_shape(client):
    html = await _html(client)
    for ticker in ("NORMAL01", "DISTP001", "OFFER001", "HIGHLY01"):
        row = re.search(r"<tr\b[^>]*>(?:(?!</tr>).)*?/bond/" + ticker + r"(?:(?!</tr>).)*?</tr>",
                        html, re.S)
        cells = re.findall(r"<td\b[^>]*>", row.group())
        assert len(cells) == 12, f"{ticker}: {len(cells)} колонок вместо 12"
    # машинное значение для сортировки не изменилось
    assert 'class="num y" data-v="6166.86"' in html


async def test_note_explains_meaning(client):
    html = await _html(client)
    assert "Доходность приведена к ближайшему событию" in html
    assert "не ожидаемый доход" in html