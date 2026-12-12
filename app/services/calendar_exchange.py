"""Opt-in ISS dates; retain baseline for incomplete or unavailable sections."""
import asyncio
from datetime import date
from time import monotonic

import httpx
from app.services.payment_schedule_service import load_payments

_cache = {}


async def exchange_plans(rows, today):
    tickers = list(dict.fromkeys(r.ticker for r in rows if r.type == 'bond'
        and getattr(r, 'source', None) != 'custom' and r.face_unit in ('SUR', 'RUB')))
    gate = asyncio.Semaphore(4)
    plans = {}

    async def one(ticker):
        async with gate:
            try:
                entry = _cache.get(ticker)
                if not entry or entry[0] < monotonic():
                    payments = await asyncio.wait_for(load_payments(ticker, include_unknown=True), 5)
                    if len(_cache) >= 256:
                        _cache.pop(next(iter(_cache)))
                    _cache[ticker] = (monotonic() + 1800, payments)
                else:
                    payments = entry[1]
                future = [p for p in payments if date.fromisoformat(p['date']) >= today]
                if future:
                    plans[ticker] = future
            except (httpx.HTTPError, ValueError, TypeError, asyncio.TimeoutError):
                return

    try:
        await asyncio.wait_for(asyncio.gather(*(one(t) for t in tickers[:60])), 10)
    except asyncio.TimeoutError:
        pass
    return plans, len(tickers)
