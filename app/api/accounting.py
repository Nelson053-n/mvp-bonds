"""Opt-in manual accounting inside the portfolio cabinet."""
import csv
import io
import logging
from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, model_validator

from app.api.deps import get_current_user, get_portfolio_or_403
from app.config import settings
from app.services.accounting_service import latest_event_date, minor, net_contributions, summarize
from app.services.cache_service import cache_service
from app.services.payment_schedule_service import load_payments, proposals
from app.services.portfolio_service import portfolio_service
from app.services.storage_service import storage_service

logger = logging.getLogger(__name__)
router = APIRouter(prefix='/portfolios/{portfolio_id}/accounting', tags=['accounting'])


async def refresh_account_snapshot(portfolio_id: int):
    cache_service.invalidate(portfolio_id)
    rows = await portfolio_service.get_table(portfolio_id)
    if any(r.no_market_data for r in rows):
        return
    securities = sum(r.current_value for r in rows)
    cash = await portfolio_service.get_cash_rub(portfolio_id)
    storage_service.save_portfolio_snapshot(
        portfolio_id, securities + cash,
        net_contributions(storage_service.get_account_operations(portfolio_id)), securities,
        no_open_positions=not rows)


async def access(portfolio_id: int, user: dict = Depends(get_current_user)):
    await get_portfolio_or_403(portfolio_id, user)
    return user


def require_feature():
    if not settings.manual_accounting_enabled:
        raise HTTPException(404, 'Ручной учёт пока недоступен')


class Initialize(BaseModel):
    cash: Decimal = Field(default=Decimal(0), ge=0, le=1000000000, decimal_places=2)
    basis: Literal['current', 'purchase'] = 'current'


class CustomBond(BaseModel):
    currency: Literal['RUB', 'USD', 'EUR', 'CNY'] = 'RUB'
    rate: Decimal | None = Field(default=None, gt=0, le=100000, decimal_places=6)

    @model_validator(mode='after')
    def currency_rate(self):
        if (self.currency == 'RUB') != (self.rate is None):
            raise ValueError('Курс нужен только для валютной сделки')
        return self

    name: str = Field(min_length=1, max_length=120, pattern=r'\S')
    nominal: Decimal = Field(gt=0, le=100000000, decimal_places=4)
    price: Decimal | None = Field(default=None, ge=0, le=100000000, decimal_places=4)


class Operation(BaseModel):
    request_id: UUID
    kind: Literal['deposit', 'withdraw', 'buy', 'sell', 'coupon', 'amortization', 'redemption', 'fee']
    event_date: date
    amount: Decimal = Field(gt=0, le=1000000000, decimal_places=2)
    quantity: Decimal = Field(default=Decimal(0), ge=0, le=10000000, decimal_places=6)
    item_id: int | None = Field(default=None, gt=0)
    ticker: str | None = Field(default=None, max_length=32, pattern=r'^[A-Za-z0-9._-]+$')
    custom_bond: CustomBond | None = None
    payment_key: str | None = Field(default=None, max_length=160, pattern=r'^moex:[0-9]+:(coupon|amortization):[0-9]{4}-[0-9]{2}-[0-9]{2}$')

    @model_validator(mode='after')
    def quantities(self):
        if self.kind in ('buy', 'sell', 'redemption') and self.quantity <= 0:
            raise ValueError('Укажите количество облигаций')
        if self.kind in ('deposit', 'withdraw') and (self.item_id or self.ticker or self.payment_key):
            raise ValueError('Пополнение и вывод относятся ко всему портфелю')
        if self.ticker and (self.kind != 'buy' or self.item_id):
            raise ValueError('Новый тикер можно указать только для покупки новой позиции')
        if self.custom_bond and (self.kind != 'buy' or self.item_id or self.ticker):
            raise ValueError('Внебиржевую бумагу можно создать только отдельной покупкой')
        if self.payment_key and self.payment_key != f'moex:{self.item_id}:{self.kind}:{self.event_date.isoformat()}':
            raise ValueError('Параметры выплаты не совпадают с предложением')
        return self


@router.get('')
async def account_state(portfolio_id: int, user=Depends(access)):
    if not settings.manual_accounting_enabled:
        return {'available': False, 'enabled': False}
    info = storage_service.get_account_info(portfolio_id)
    if not info:
        return {'available': True, 'enabled': False}
    operations = storage_service.get_account_operations(portfolio_id)
    rows = await portfolio_service.get_table(portfolio_id)
    with storage_service._connect() as conn:
        items = [dict(zip(('id', 'ticker', 'quantity', 'source', 'custom_price', 'custom_name'), r)) for r in conn.execute(
            'SELECT id,ticker,quantity,source,custom_price,custom_name FROM portfolio_items WHERE portfolio_id=? ORDER BY id', (portfolio_id,))]
    plans = storage_service.otc_forecast([portfolio_id])
    for item in items:
        item['schedule'] = plans.get(item['id'], [])
    return {'available': True, 'enabled': True, **info, 'operations': operations,
            'items': items, 'totals': summarize(operations, rows)}


@router.post('/initialize')
async def initialize(portfolio_id: int, payload: Initialize, user=Depends(access)):
    require_feature()
    rows = await portfolio_service.get_table(portfolio_id)
    if any(r.type != 'bond' or r.source == 'tbank' or r.face_unit not in (None, '', 'RUB', 'SUR') for r in rows):
        raise HTTPException(400, 'Первая версия учёта поддерживает только ручные рублёвые облигации')
    if any(r.no_market_data or r.current_value <= 0 for r in rows):
        raise HTTPException(400, 'Сначала загрузите актуальные цены всех позиций')
    if payload.basis == 'purchase' and any(not r.purchase_date or r.purchase_date > latest_event_date().isoformat() for r in rows):
        raise HTTPException(400, 'Для восстановления укажите дату покупки каждой позиции')
    try:
        storage_service.initialize_account(portfolio_id, minor(payload.cash), payload.basis, rows)
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    await refresh_account_snapshot(portfolio_id)
    return {'ok': True}


@router.post('/operations')
async def add_operation(portfolio_id: int, payload: Operation, user=Depends(access)):
    require_feature()
    if not storage_service.accounting_enabled(portfolio_id):
        raise HTTPException(409, 'Сначала включите учёт')
    new_item = None
    fx_details = None
    amount = payload.amount
    if payload.custom_bond:
        bond = payload.custom_bond
        if bond.rate is not None:
            from decimal import ROUND_HALF_UP
            fx_details = f'{amount} {bond.currency} × {bond.rate} ₽; номинал {bond.nominal}'
            amount = (amount * bond.rate).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            if not 0 < amount <= 1000000000:
                raise HTTPException(400, 'Сумма сделки вне допустимого диапазона в рублях')
            nominal = (bond.nominal * bond.rate).quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)
            if not 0 < nominal <= 100000000:
                raise HTTPException(400, 'Проверьте номинал и курс')
            price = None if bond.price is None else (bond.price * bond.rate).quantize(
                Decimal('0.0001'), rounding=ROUND_HALF_UP)
            bond = bond.model_copy(update={'nominal': nominal, 'price': price})
        unit_cost = amount / payload.quantity
        price = bond.price if bond.price is not None else unit_cost.quantize(Decimal('0.0001'))
        if price > 100000000 or (bond.price is None and price == 0):
            raise HTTPException(400, 'Укажите допустимую оценку одной бумаги')
        new_item = {'ticker': f'OTC-{payload.request_id.hex[:24]}', 'price': float(unit_cost),
                    'name': bond.name.strip(), 'nominal': float(bond.nominal), 'valuation': float(price)}
    elif payload.ticker:
        from app.services.moex_service import moex_service
        snapshot = await moex_service.get_bond_snapshot(payload.ticker.upper())
        if snapshot.face_unit not in ('SUR', 'RUB', ''):
            raise HTTPException(400, 'Поддерживаются только рублёвые облигации')
        new_item = {'ticker': snapshot.ticker, 'price': float(payload.amount / payload.quantity)}
    data = {'kind': payload.kind, 'event_date': payload.event_date.isoformat(),
            'amount_minor': minor(amount), 'fx_details': fx_details, 'quantity': str(payload.quantity), 'item_id': payload.item_id,
            'external_key': payload.payment_key or f'manual:{payload.request_id}',
            'source': 'moex_confirmed' if payload.payment_key else 'manual'}
    try:
        op_id = storage_service.add_account_operation(portfolio_id, data, new_item)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    await refresh_account_snapshot(portfolio_id)
    return {'ok': True, 'operation_id': op_id}


@router.delete('/operations/{operation_id}')
async def undo_operation(portfolio_id: int, operation_id: int, user=Depends(access)):
    require_feature()
    try:
        storage_service.undo_account_operation(portfolio_id, operation_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    await refresh_account_snapshot(portfolio_id)
    return {'ok': True}


class Valuation(BaseModel):
    item_id: int = Field(gt=0)
    price: Decimal = Field(ge=0, le=100000000, decimal_places=4)


class PlannedPayment(BaseModel):
    due: date
    coupon: Decimal = Field(ge=0, le=100000000, decimal_places=4)
    principal: Decimal = Field(ge=0, le=100000000, decimal_places=4)


class OtcSchedule(BaseModel):
    item_id: int = Field(gt=0)
    payments: list[PlannedPayment] = Field(max_length=480)


@router.put('/schedule')
async def save_schedule(portfolio_id: int, payload: OtcSchedule, user=Depends(access)):
    require_feature()
    if not storage_service.accounting_enabled(portfolio_id):
        raise HTTPException(400, 'Сначала включите учёт')
    if len({p.due for p in payload.payments}) != len(payload.payments):
        raise HTTPException(400, 'Объедините выплаты одной даты в одну строку')
    if any(not (p.coupon or p.principal) for p in payload.payments):
        raise HTTPException(400, 'Укажите сумму купона или возврата номинала')
    try:
        storage_service.replace_otc_forecast(portfolio_id, payload.item_id, payload.payments)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    logger.info('AUDIT otc_forecast portfolio_id=%d item_id=%d', portfolio_id, payload.item_id)
    return {'saved': len(payload.payments)}


@router.post('/valuation')
async def valuation(portfolio_id: int, payload: Valuation, user=Depends(access)):
    require_feature()
    if not storage_service.accounting_enabled(portfolio_id):
        raise HTTPException(409, 'Сначала включите учёт')
    try:
        storage_service.set_account_valuation(portfolio_id, payload.item_id, float(payload.price))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    logger.info('AUDIT manual_valuation portfolio_id=%d item_id=%d price=%s', portfolio_id, payload.item_id, payload.price)
    await refresh_account_snapshot(portfolio_id)
    return {'ok': True}


@router.get('/payments')
async def pending_payments(portfolio_id: int, user=Depends(access)):
    require_feature()
    info = storage_service.get_account_info(portfolio_id)
    if not info:
        raise HTTPException(409, 'Сначала включите учёт')
    if not storage_service.check_rate_limit(f'manual_payments:{portfolio_id}', 60, 3):
        raise HTTPException(429, 'График недавно загружался. Повторите через минуту.')
    operations = storage_service.get_account_operations(portfolio_id)
    with storage_service._connect() as conn:
        items = conn.execute("SELECT id,ticker FROM portfolio_items WHERE portfolio_id=? AND source!='custom'", (portfolio_id,)).fetchall()
    out, errors = [], []
    for iid, ticker in items:
        try:
            out.extend(proposals(iid, ticker, await load_payments(ticker), operations, info['started_on']))
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            logger.warning('Payment schedule failed ticker=%s: %s', ticker, type(exc).__name__)
            errors.append(ticker)
    return {'payments': out, 'unavailable_tickers': errors,
            'notice': 'Это график, а не подтверждение зачисления. Проверьте сумму и право на выплату у брокера.'}


@router.get('/export.xlsx')
async def export_excel(portfolio_id: int, user=Depends(access)):
    from fastapi.responses import Response
    from starlette.concurrency import run_in_threadpool
    from app.services.journal_excel import journal_xlsx
    require_feature()
    state = await account_state(portfolio_id, user)
    if not state.get('enabled'):
        raise HTTPException(400, 'Сначала включите учёт')
    content = await run_in_threadpool(journal_xlsx, state)
    return Response(content, media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                    headers={'Content-Disposition': 'attachment; filename=portfolio.xlsx', 'Cache-Control': 'no-store'})


@router.get('/export')
async def export_journal(portfolio_id: int, user=Depends(access)):
    require_feature()
    output = io.StringIO()
    from app.services.csv_import import csv_text
    writer = csv.writer(output)
    writer.writerow(['date', 'kind', 'item_id', 'amount_rub', 'quantity', 'source'])
    for op in storage_service.get_account_operations(portfolio_id):
        writer.writerow([csv_text(op['event_date']), csv_text(op['kind']), op['item_id'],
                         f"{op['amount_minor']/100:.2f}", op['quantity'], csv_text(op['source'])])
    return StreamingResponse(iter([output.getvalue()]), media_type='text/csv',
                             headers={'Content-Disposition': 'attachment; filename=operations.csv'})
