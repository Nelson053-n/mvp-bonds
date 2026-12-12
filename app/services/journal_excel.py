"""XLSX report from confirmed manual operations only."""
from datetime import date
from io import BytesIO
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE


def journal_xlsx(state):
    book = Workbook()
    book.remove(book.active)
    names = {i['id']: i.get('custom_name') or i['ticker'] for i in state['items']}
    titles = dict(deposit='Пополнение', withdraw='Вывод', opening='Начальная позиция',
                  buy='Покупка', sell='Продажа', coupon='Купон', fee='Комиссия',
                  redemption='Погашение', amortization='Амортизация')

    def sheet(name, labels, widths):
        page = book.create_sheet(name)
        page.freeze_panes = 'A2'
        page.append(labels)
        for cell, width in zip(page[1], widths):
            cell.font = Font(bold=True, color='FFFFFF')
            cell.fill = PatternFill('solid', fgColor='193B59')
            page.column_dimensions[cell.column_letter].width = width
        return page

    summary = sheet('Итог', ['Показатель', 'Значение'], [38, 22])
    for key, label in [('assets', 'Активы, ₽'), ('cash', 'Свободные средства, ₽'),
                       ('coupons', 'Получено купонов, ₽'), ('fees', 'Комиссии, ₽'),
                       ('principal', 'Возврат номинала, ₽'), ('price_result', 'Сделки и переоценка, ₽'),
                       ('result', 'Результат, ₽'), ('xirr_pct', 'XIRR, % годовых')]:
        value = state['totals'][key]
        if key == 'assets' and not state['totals']['valuation_complete']:
            value = None
        summary.append([label, 'Нет оценки' if value is None else value])
        summary.cell(summary.max_row, 2).number_format = '#,##0.00'
    for name in ['Операции', 'Купоны']:
        page = sheet(name, ['Дата', 'Операция', 'Бумага', 'Сумма, ₽', 'Количество'], [16, 26, 40, 20, 18])
        for op in state['operations']:
            if name == 'Купоны' and op['kind'] != 'coupon':
                continue
            page.append([date.fromisoformat(op['event_date']), titles[op['kind']], None,
                         op['amount_minor'] / 100, float(op['quantity']) if op.get('quantity') else None])
            idx = page.max_row
            cell = page.cell(idx, 3)
            cell.value = ILLEGAL_CHARACTERS_RE.sub('', names.get(op.get('item_id')) or '—')
            cell.data_type = 's'
            page.cell(idx, 4).number_format = '#,##0.00'
        page.auto_filter.ref = page.dimensions
    result = BytesIO()
    book.save(result)
    return result.getvalue()
