"""Atomic journal writes and position updates for manual accounting."""
import json
import logging
from datetime import date, datetime, timezone

from app.services.accounting_service import amortization_per_bond, latest_event_date, replay, minor

logger = logging.getLogger(__name__)


class AccountingMixin:
    def assert_legacy_position_write(self, portfolio_id: int):
        if self.accounting_enabled(portfolio_id):
            from app.exceptions import ValidationError
            raise ValidationError('В этом портфеле количество и состав меняются через журнал операций')

    def accounting_enabled(self, portfolio_id: int) -> bool:
        with self._connect() as conn:
            return conn.execute('SELECT 1 FROM manual_accounts WHERE portfolio_id=?', (portfolio_id,)).fetchone() is not None

    @staticmethod
    def _account_operations(conn, portfolio_id):
        cursor = conn.execute('SELECT id, item_id, kind, event_date, amount_minor, quantity, source, external_key, fx_details '
                              'FROM manual_operations WHERE portfolio_id=? ORDER BY event_date, id', (portfolio_id,))
        names = [c[0] for c in cursor.description]
        return [dict(zip(names, row)) for row in cursor.fetchall()]

    def get_account_operations(self, portfolio_id: int) -> list[dict]:
        with self._connect() as conn:
            return self._account_operations(conn, portfolio_id)

    def get_account_info(self, portfolio_id: int):
        with self._connect() as conn:
            row = conn.execute('SELECT started_on, basis FROM manual_accounts WHERE portfolio_id=?', (portfolio_id,)).fetchone()
        return {'started_on': row[0], 'basis': row[1]} if row else None

    def initialize_account(self, portfolio_id: int, opening_cash: int, basis: str, rows: list) -> None:
        today = date.today().isoformat()
        started = min((r.purchase_date for r in rows), default=today) if basis == 'purchase' else today
        with self._connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            if conn.execute('SELECT 1 FROM manual_accounts WHERE portfolio_id=?', (portfolio_id,)).fetchone():
                raise ValueError('Учёт уже включён')
            if conn.execute('SELECT 1 FROM portfolio_sync WHERE portfolio_id=?', (portfolio_id,)).fetchone():
                raise ValueError('Для брокерского портфеля ручной учёт недоступен')
            current = conn.execute('SELECT id, quantity, purchase_price FROM portfolio_items '
                                   'WHERE portfolio_id=? AND deleted_at IS NULL', (portfolio_id,)).fetchall()
            if {r[0]: (r[1], r[2]) for r in current} != {r.id: (r.quantity, r.purchase_price) for r in rows}:
                raise ValueError('Позиции изменились. Обновите страницу и повторите.')
            conn.execute('INSERT INTO manual_accounts VALUES (?, ?, ?)', (portfolio_id, started, basis))
            for row in rows:
                cost = minor(row.purchase_price * row.quantity if basis == 'purchase' else row.current_value)
                when = row.purchase_date if basis == 'purchase' else today
                conn.execute('INSERT INTO manual_operations (portfolio_id,item_id,kind,event_date,amount_minor,quantity,source) '
                             'VALUES (?,?,?,?,?,?,?)', (portfolio_id, row.id, 'opening', when, cost, str(row.quantity), 'opening'))
            if opening_cash:
                conn.execute('INSERT INTO manual_operations (portfolio_id,kind,event_date,amount_minor,source) '
                             'VALUES (?,?,?,?,?)', (portfolio_id, 'deposit', started, opening_cash, 'opening'))
            conn.commit()
        logger.info('AUDIT manual_account_initialized portfolio_id=%d basis=%s', portfolio_id, basis)

    def add_account_operation(self, portfolio_id: int, data: dict, new_item: dict | None = None) -> int:
        with self._connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            account = conn.execute('SELECT started_on FROM manual_accounts WHERE portfolio_id=?', (portfolio_id,)).fetchone()
            if not account:
                raise ValueError('Сначала включите учёт операций')
            if not account[0] <= data['event_date'] <= latest_event_date().isoformat():
                raise ValueError('Дата должна быть между началом учёта и сегодняшним днём')
            existing = conn.execute('SELECT id FROM manual_operations WHERE portfolio_id=? AND external_key=?',
                                    (portfolio_id, data['external_key'])).fetchone()
            if existing:
                return existing[0]
            iid = data.get('item_id')
            if new_item:
                count = conn.execute('SELECT COUNT(*) FROM portfolio_items WHERE portfolio_id=? AND deleted_at IS NULL', (portfolio_id,)).fetchone()[0]
                from app.config import settings
                if count >= settings.max_items_per_portfolio:
                    raise ValueError('Достигнут лимит инструментов')
                custom = 'name' in new_item
                iid = conn.execute(
                    'INSERT INTO portfolio_items (portfolio_id,ticker,instrument_type,quantity,purchase_price,'
                    'source,purchase_date,custom_name,custom_nominal,custom_price) '
                    "VALUES (?,?,'bond',0,?,?,?,?,?,?)",
                    (portfolio_id, new_item['ticker'], new_item['price'], 'custom' if custom else 'manual',
                     data['event_date'], new_item.get('name'), new_item.get('nominal'), new_item.get('valuation')),
                ).lastrowid
            if iid:
                item = conn.execute('SELECT instrument_type,source FROM portfolio_items WHERE id=? AND portfolio_id=?', (iid, portfolio_id)).fetchone()
                if not item or item[0] != 'bond' or item[1] == 'tbank':
                    raise ValueError('Облигация не принадлежит этому ручному портфелю')
                if item[1] == 'custom' and data['kind'] in ('buy', 'sell', 'redemption', 'amortization'):
                    later = conn.execute(
                        "SELECT 1 FROM manual_operations WHERE portfolio_id=? AND item_id=? "
                        "AND kind='amortization' AND event_date>? LIMIT 1",
                        (portfolio_id, iid, data['event_date']),
                    ).fetchone()
                    if later:
                        raise ValueError('Сначала отмените более позднюю амортизацию этой бумаги')
            if data['kind'] in ('buy', 'sell', 'coupon', 'amortization', 'redemption') and not iid:
                raise ValueError('Выберите облигацию')
            cur = conn.execute('INSERT INTO manual_operations (portfolio_id,item_id,kind,event_date,amount_minor,quantity,source,external_key) '
                               'VALUES (?,?,?,?,?,?,?,?)', (portfolio_id, iid, data['kind'], data['event_date'], data['amount_minor'],
                                data.get('quantity', '0'), data.get('source', 'manual'), data['external_key']))
            op_id = cur.lastrowid
            if data.get('fx_details'):
                conn.execute('UPDATE manual_operations SET fx_details=? WHERE id=?', (data['fx_details'], op_id))
            operations = self._account_operations(conn, portfolio_id)
            state = replay(operations)
            self._apply_account_positions(conn, portfolio_id, state)
            if data['kind'] == 'amortization':
                self._apply_custom_amortization(conn, portfolio_id, operations, op_id)
            conn.commit()
        logger.info('AUDIT manual_operation_added portfolio_id=%d operation_id=%d kind=%s', portfolio_id, op_id, data['kind'])
        return op_id

    @staticmethod
    def _apply_custom_amortization(conn, portfolio_id, operations, op_id):
        op = next(o for o in operations if o['id'] == op_id)
        if not op['item_id']:
            return
        before = conn.execute(
            "SELECT custom_price,custom_nominal FROM portfolio_items WHERE id=? AND portfolio_id=? AND source='custom'",
            (op['item_id'], portfolio_id),
        ).fetchone()
        if before is None:
            return
        delta = float(amortization_per_bond(operations, op))
        remaining_nominal = before[1] if before[1] is not None else 1000
        if round(remaining_nominal - delta, 4) <= 0:
            raise ValueError('Частичная выплата обнуляет номинал. Проверьте сумму или используйте полное погашение.')
        conn.execute('UPDATE manual_operations SET amortization_before=? WHERE id=?',
                     (json.dumps(dict(zip(('price', 'nominal'), before))), op_id))
        conn.execute('UPDATE portfolio_items SET '
                     'custom_price = MAX(0, ROUND(COALESCE(custom_price, purchase_price) - ?, 4)), '
                     'custom_nominal = MAX(0, ROUND(COALESCE(custom_nominal, 1000) - ?, 4)) '
                     'WHERE id=? AND portfolio_id=?', (delta, delta, op['item_id'], portfolio_id))

    def otc_forecast(self, portfolio_ids):
        if not portfolio_ids:
            return {}
        marks = ','.join('?' for _ in portfolio_ids)
        result = {}
        with self._connect() as conn:
            for iid, due, coupon, principal in conn.execute(
                f'''SELECT i.id, f.due, f.coupon, f.principal FROM portfolio_items i
                    JOIN otc_forecast f ON i.id=f.item_id WHERE i.portfolio_id IN ({marks})
                    AND i.source='custom' AND i.deleted_at IS NULL ORDER BY f.due''', portfolio_ids):
                result.setdefault(iid, []).append(dict(due=due, coupon=coupon, principal=principal))
        return result

    def replace_otc_forecast(self, pid, iid, payments):
        from decimal import Decimal
        from datetime import date
        with self._connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            item = conn.execute('''SELECT custom_nominal FROM portfolio_items WHERE id=? AND portfolio_id=?
                                   AND source='custom' AND instrument_type='bond' AND deleted_at IS NULL
                                   AND quantity>0''', (iid, pid)).fetchone()
            if not item:
                raise ValueError('Выберите открытую внебиржевую облигацию')
            balance = Decimal(str(item[0] if item[0] is not None else 1000))
            for entry in sorted(payments, key=lambda e: e.due):
                if entry.due < date.today():
                    continue
                if balance <= 0 or entry.principal > balance:
                    raise ValueError('Проверьте остаток номинала и дату последней выплаты')
                balance -= entry.principal
            conn.execute('DELETE FROM otc_forecast WHERE item_id=?', (iid,))
            conn.executemany('INSERT INTO otc_forecast VALUES (?,?,?,?)', [
                (iid, e.due.isoformat(), str(e.coupon), str(e.principal)) for e in payments])
            conn.commit()

    def set_account_valuation(self, portfolio_id, item_id, price):
        with self._connect() as conn:
            cur = conn.execute("UPDATE portfolio_items SET custom_price=? WHERE id=? AND portfolio_id=? "
                               "AND source='custom' AND deleted_at IS NULL", (price, item_id, portfolio_id))
            if not cur.rowcount:
                raise ValueError('Ручная оценка доступна только для внебиржевой позиции')
            # An explicit valuation supersedes the automatic price changes already recorded.
            conn.execute("UPDATE manual_operations SET amortization_before=json_remove(amortization_before, '$.price') "
                         "WHERE portfolio_id=? AND item_id=? AND amortization_before IS NOT NULL",
                         (portfolio_id, item_id))
            conn.commit()

    @staticmethod
    def _apply_account_positions(conn, portfolio_id, state):
        for iid, pos in state['positions'].items():
            # Keep closed positions outside the table while their cash flows remain in the journal.
            deleted = datetime.now(timezone.utc).isoformat() if not pos['quantity'] else None
            conn.execute('UPDATE portfolio_items SET quantity=?, deleted_at=? WHERE id=? AND portfolio_id=?',
                         (float(pos['quantity']), deleted, iid, portfolio_id))

    def undo_account_operation(self, portfolio_id: int, operation_id: int):
        with self._connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            last = conn.execute("SELECT id FROM manual_operations WHERE portfolio_id=? AND source!='opening' ORDER BY id DESC LIMIT 1", (portfolio_id,)).fetchone()
            if not last or last[0] != operation_id:
                raise ValueError('Можно отменить только последнюю добавленную операцию')
            before = conn.execute(
                "SELECT o.item_id,o.amortization_before FROM manual_operations o JOIN portfolio_items i ON i.id=o.item_id "
                "WHERE o.id=? AND o.kind='amortization' AND i.source='custom'", (operation_id,),
            ).fetchone()
            if before is not None:
                item_id, saved = before
                if saved is None:
                    raise ValueError('Для старой амортизации не сохранены исходная цена и номинал')
                values = json.loads(saved)
                conn.execute('UPDATE portfolio_items SET custom_nominal=?, '
                             'custom_price=CASE WHEN ? THEN ? ELSE custom_price END WHERE id=? AND portfolio_id=?',
                             (values['nominal'], 'price' in values, values.get('price'), item_id, portfolio_id))
            conn.execute('DELETE FROM manual_operations WHERE id=? AND portfolio_id=?', (operation_id, portfolio_id))
            state = replay(self._account_operations(conn, portfolio_id))
            conn.execute('UPDATE portfolio_items SET quantity=0,deleted_at=? WHERE portfolio_id=? AND id NOT IN '
                         '(SELECT item_id FROM manual_operations WHERE portfolio_id=? AND item_id IS NOT NULL)',
                         (datetime.now(timezone.utc).isoformat(), portfolio_id, portfolio_id))
            self._apply_account_positions(conn, portfolio_id, state)
            conn.commit()
        logger.info('AUDIT manual_operation_undone portfolio_id=%d operation_id=%d', portfolio_id, operation_id)
