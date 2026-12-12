"""Forecast from RUB-denominated InstrumentMetrics; not a record of settlements."""
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP


def amount(value, qty):
    if value is None or value <= 0:
        return None
    return float((Decimal(str(value)) * Decimal(str(qty))).quantize(
        Decimal('0.01'), rounding=ROUND_HALF_UP))


def forecast(rows, start: date, end: date, plans=None, exchange=None):
    events = []
    for row in rows:
        if row.type != 'bond' or not row.quantity or row.quantity <= 0:
            continue
        common = {'ticker': row.ticker, 'name': row.name or row.ticker}
        schedule = (plans or {}).get(getattr(row, 'id', None))
        if schedule:
            for entry in schedule:
                if not start.isoformat() <= entry['due'] <= end.isoformat():
                    continue
                for field, kind in [('coupon', 'coupon'), ('principal', 'maturity')]:
                    value = Decimal(entry[field])
                    if value > 0:
                        events.append({**common, 'date': entry['due'], 'type': kind,
                                       'source': 'manual', 'estimated': True,
                                       'amount': amount(value, row.quantity)})
            continue
        maturity = row.maturity_date
        published = (exchange or {}).get(row.ticker, []) if getattr(row, 'source', None) != 'custom' else []
        sections = {p['kind'] for p in published}
        for payment in published:
            if not start.isoformat() <= payment['date'] <= end.isoformat():
                continue
            kind = 'coupon' if payment['kind'] == 'coupon' else 'maturity'
            events.append({**common, 'date': payment['date'], 'type': kind,
                           'source': 'MOEX', 'estimated': False,
                           'amount': amount(payment['value'], row.quantity)})
        first = None if 'coupon' in sections else row.next_coupon_date
        period = int(row.coupon_period or 0)
        day = first
        cutoff = min(end, maturity) if maturity else end
        if day and day < start and period > 0:
            day += timedelta(days=((start - day).days + period - 1) // period * period)
        while day and start <= day <= cutoff:
            future_floater = day != first and getattr(row, 'is_floater', False)
            events.append({**common, 'date': day.isoformat(), 'type': 'coupon',
                           'estimated': day != first,
                           'amount': None if future_floater else amount(row.coupon, row.quantity)})
            if period <= 0 or period > (cutoff - day).days:
                break
            day += timedelta(days=period)
        if 'amortization' not in sections and maturity and start <= maturity <= end:
            events.append({**common, 'date': maturity.isoformat(), 'type': 'maturity',
                           'estimated': True,
                           'amount': amount(getattr(row, 'nominal', None), row.quantity)})
        for field, kind in [('offer_date', 'offer'), ('buyback_date', 'buyback')]:
            day = getattr(row, field, None)
            if day and start <= day <= cutoff:
                events.append({**common, 'date': day.isoformat(), 'type': kind, 'amount': None})
    return sorted(events, key=lambda event: (event['date'], event['type']))


def monthly(rows, start: date, plans=None, exchange=None):
    """Calendar months from start (inclusive); input amounts already in RUB."""
    months = {}
    for index in range(37):
        year, month = divmod(start.month - 1 + index, 12)
        first = date(start.year + year, month + 1, 1)
        if index < 36:
            key = first.isoformat()[:7]
            months[key] = dict(month=key, coupon=0, maturity=0, unknown=0, offers=[])
    for event in forecast(rows, start, first - timedelta(days=1), plans, exchange):
        bucket = months[event['date'][:7]]
        kind = event['type']
        if kind in ('offer', 'buyback'):
            bucket['offers'].append(event['date'] + ' ' + event['ticker'])
        elif event['amount'] is None:
            bucket['unknown'] += 1
        else:
            bucket[kind] += int(Decimal(str(event['amount'])) * 100)
    return dict(start=start.isoformat(), months=list(months.values()),
                missing_dates=sum(1 for row in rows if row.type == 'bond'
                                  and row.quantity and not row.next_coupon_date
                                  and getattr(row, 'id', None) not in (plans or {})
                                  and not any(p['kind'] == 'coupon' for p in (exchange or {}).get(row.ticker, []))))
