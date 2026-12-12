"""Signals from actual portfolio observations. No rating or price imputation."""
from collections import defaultdict
from datetime import date


def issuer_exposures(rows):
    from app.services.accounting_service import minor
    groups = {}
    total = 0
    for row in rows:
        if (row.type != 'bond' or not row.quantity or row.quantity <= 0 or getattr(row, 'no_market_data', False)
                or not row.current_value or row.current_value <= 0):
            continue
        value = minor(row.current_value)
        total += value
        issuer = getattr(row, 'emitter_id', None)
        key = 'moex:' + issuer if issuer else 'issue:' + row.ticker
        group = groups.setdefault(key, dict(id=key, value=0, tickers=[],
            name='Эмитент MOEX ' + issuer if issuer else 'Отдельный выпуск ' + row.ticker))
        group['value'] += value
        if row.ticker not in group['tickers']:
            group['tickers'].append(row.ticker)
    return dict(total=total, issuers=sorted(groups.values(), key=lambda g: -g['value']))


def risk_signals(rows, today: date):
    buckets = defaultdict(float)
    issuers = defaultdict(float)
    issues = defaultdict(set)
    total = 0.0
    signals = {}

    def add(code, ticker, text, severity='medium'):
        signals[code, ticker] = dict(type=code, ticker=ticker, severity=severity,
                                     text=f'{text} · портфель на {today:%d.%m.%Y}')

    for row in rows:
        if row.type != 'bond' or not row.quantity or row.quantity <= 0:
            continue
        key = row.ticker
        if getattr(row, 'no_market_data', False):
            add('missing_price', key, f'{key}: нет котировки, позиция исключена из оценки рисков', 'high')
            continue
        as_of = getattr(row, 'close_as_of', None)
        if as_of and (today - as_of).days > 3:
            add('stale_close', key, f'{key}: цена предыдущей сессии MOEX от {as_of:%d.%m.%Y} '
                'старше трёх календарных дней. Проверьте торговый календарь и свежесть оценки')
        if not getattr(row, 'is_traded', True):
            add('trading', key, f'{key}: нет торгов на основной площадке по данным MOEX', 'high')
        if getattr(row, 'is_floater', False) and not getattr(row, 'coupon', None):
            add('coupon_unknown', key, f'{key}: не подтверждена сумма ближайшего плавающего купона')
        y = getattr(row, 'market_yield', None)
        if y is not None and y >= 40:
            add('yield_warning', key, f'{key}: доходность MOEX {y:.2f}% при пороге 40%; проверьте условия оферты и кредитный риск')
        value = row.current_value or 0
        if value > 0:
            total += value
            issuer = getattr(row, 'emitter_id', None)
            if issuer:
                issuers[issuer] += value
                issues[issuer].add(key)
            trades = getattr(row, 'session_trades', None)
            timestamp = getattr(row, 'market_time', None)
            if timestamp and trades is not None and 0 <= trades < 5:
                add('low_activity', key, f'{key}: сделок за сессию MOEX на {timestamp}: {trades}. '
                    'Проверьте ликвидность и спред перед сделкой', 'low')
            if row.maturity_date and row.maturity_date >= today:
                buckets[row.maturity_date.strftime('%Y-%m')] += value
    for issuer, value in issuers.items():
        if value / total > 0.2:
            names = ', '.join(sorted(issues[issuer])[:3])
            add('issuer_share', min(issues[issuer]), f'Эмитент MOEX {issuer} ({names}): '
                f'{value/total:.1%} стоимости оценённых облигаций при пороге 20%')
    for month, value in sorted(buckets.items()):
        share = value / total
        if share >= 0.3:
            add('maturity_cluster', month,
                f'{month}: срок погашения у {share:.1%} стоимости оценённых облигаций (порог 30%). '
                'Проверьте план реинвестирования', 'low')
    return list(signals.values())
