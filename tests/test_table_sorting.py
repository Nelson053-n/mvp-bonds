"""Сортировка по заголовкам в служебных таблицах (админка, настройки, журнал).

Регресс-гейт: у каждой таблицы данных, где есть заголовки, должно остаться
возможным отсортировать строки по клику. Проверяем разметку (data-sort),
наличие делегированного обработчика и согласованность версии статики с SW.
"""
import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_DASHBOARD = _ROOT / "app" / "ui" / "dashboard.html"
_APP_JS = _ROOT / "app" / "ui" / "static" / "app.js"
_SW_JS = _ROOT / "app" / "ui" / "sw.js"

# Таблицы, где заголовки обязаны быть сортируемыми (по tbody/секции).
_EXPECTED_SORTABLE = {
    "adm-users-body": 11,
    "adm-audit-body": 8,
    "adm-portfolios-body": 6,
    "adm-backup-body": 4,
    "adm-payments-body": 5,
    "adm-support-body": 5,
    "adm-mail-in-body": 3,
    "adm-mail-out-body": 3,
    "settings-portfolios-body": 4,
    "ma-history": 6,
}


def _table_head_for(tbody_id: str) -> list[str]:
    """Заголовки (в порядке следования) той таблицы, где лежит данный tbody."""
    html = _DASHBOARD.read_text(encoding="utf-8")
    pos = html.find(f'id="{tbody_id}"')
    assert pos >= 0, f"не найден tbody {tbody_id}"
    start = html.rfind("<table", 0, pos)
    assert start >= 0, f"не найдена таблица для {tbody_id}"
    thead = html[start:pos]
    return re.findall(r"<th\b[^>]*>", thead)


def test_data_tables_have_sortable_headers():
    missing = {}
    for tbody_id, expected in _EXPECTED_SORTABLE.items():
        heads = _table_head_for(tbody_id)
        sortable = [h for h in heads if re.search(r"\bdata-sort\b", h)]
        if len(sortable) != expected:
            missing[tbody_id] = (len(sortable), expected)
    assert not missing, f"заголовки без data-sort (есть, ожидалось): {missing}"


def test_action_columns_are_not_sortable():
    for tbody_id in _EXPECTED_SORTABLE:
        for head in _table_head_for(tbody_id):
            if "no-sort" in head:
                assert not re.search(r"\bdata-sort\b", head), (
                    f"{tbody_id}: колонка действий помечена data-sort"
                )


def test_sort_handler_and_sort_values_exist():
    js = _APP_JS.read_text(encoding="utf-8")
    assert "th[data-sort]" in js, "нет делегированного обработчика клика по заголовку"
    assert "_applyColumnSort" in js, "нет функции сортировки строк"
    assert "_parseSortable" in js, "нет разбора чисел и дат для сортировки"
    # ячейки с нечисловым текстом (размер бэкапа, дата письма, последний вход)
    # обязаны отдавать машинное значение, иначе сортировка врёт.
    for marker in ("dataset.sortValue = String(b.size)",
                   "tdMailDate.dataset.sortValue",
                   "tdLastLogin.dataset.sortValue"):
        assert marker in js, f"нет машинного значения для сортировки: {marker}"


def test_static_version_matches_service_worker():
    dashboard = _DASHBOARD.read_text(encoding="utf-8")
    sw = _SW_JS.read_text(encoding="utf-8")
    m = re.search(r'/static/app\.js\?v=(\d+)', dashboard)
    assert m, "dashboard.html не подключает app.js с версией"
    version = m.group(1)
    assert f"'{version}'" not in sw  # sanity: версия — число, не строка кавычек
    assert f"'/static/app.js?v={version}'" in sw, (
        f"sw.js кэширует другую версию app.js, чем подключает dashboard (v={version})"
    )
    assert f"bond-ai-v{version}" in sw, "CACHE_NAME не совпадает с версией статики"