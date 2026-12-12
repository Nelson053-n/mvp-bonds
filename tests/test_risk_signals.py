from datetime import date
from types import SimpleNamespace
from app.services.risk_signals import risk_signals

DAY = date(2026, 12, 12)


def bond(**changes):
    return SimpleNamespace(**(dict(ticker='A', type='bond', quantity=1, current_value=100,
        maturity_date=date(2027, 3, 1), market_yield=15) | changes))


def test_issuer_exposure_totals():
    from app.services.risk_signals import issuer_exposures
    data = issuer_exposures([bond(emitter_id='42'), bond(ticker='B', emitter_id='42'),
                             bond(ticker='C'), bond(quantity=0), bond(no_market_data=True)])
    assert data['total'] == 30000
    assert [x['value'] for x in data['issuers']] == [20000, 10000]
    assert data['issuers'][0]['tickers'] == ['A', 'B']


def test_exclude_missing_and_stocks():
    rows = [bond(no_market_data=True), bond(type='stock'), bond(quantity=0)]
    assert [a['type'] for a in risk_signals(rows, DAY)] == ['missing_price']


def test_aggregate_maturity_by_month_across_accounts():
    rows = [bond(current_value=15), bond(current_value=15, maturity_date=date(2027, 3, 31)),
            bond(ticker='B', current_value=70, maturity_date=None)]
    signals = risk_signals(rows, DAY)
    assert len(signals) == 1 and '30.0%' in signals[0]['text']
    rows[-1].current_value += 1
    assert risk_signals(rows, DAY) == []


def test_issuer_id_and_timestamped_activity():
    rows = [bond(ticker='A1', emitter_id='123', current_value=11, session_trades=3,
                 market_time='2026-12-11 18:30'), bond(ticker='B2', emitter_id='123', current_value=10),
            bond(ticker='A3', current_value=79, session_trades=0)]
    signals = risk_signals(rows, DAY)
    assert [s['ticker'] for s in signals if s['type'] == 'low_activity'] == ['A1']
    concentration = [s['text'] for s in signals if s['type'] == 'issuer_share']
    assert len(concentration) == 1 and '21.0%' in concentration[0] and 'A1, B2' in concentration[0]


def test_stale_close_threshold():
    assert not risk_signals([bond(close_as_of=date(2026, 12, 9), maturity_date=None)], DAY)
    assert risk_signals([bond(close_as_of=date(2026, 12, 8), maturity_date=None)], DAY)[0]['type'] == 'stale_close'


def test_yield_groups_by_moex_id_not_name():
    from app.services.risk_signals import yield_groups
    a = bond(ticker='RU000A10BPN7', emitter_id='3592', market_yield=148.16,
             current_price=762.2, nominal=1000, next_coupon_date=date(2026, 12, 20))
    b = bond(ticker='RU000A10BFJ6', emitter_id='3592', market_yield=147.98,
             offer_date=date(2026, 12, 11))
    data = yield_groups([a, a, b, bond(name='Полипласт'), bond(no_market_data=True)], DAY)
    assert data['total'] == 400 and len(data['groups']) == 2
    group = data['groups'][0]
    assert group['value'] == 300 and group['name'] == 'Полипласт'
    first, second = group['issues']
    assert first['discount'] == 23.78 and first['coupon'] == '2026-12-20'
    assert second['offer'] is None and second['discount'] is None


def test_offer_hint_only_for_future_offer():
    for day, expected in [(None, False), (date(2027, 1, 1), True)]:
        signals = risk_signals([bond(market_yield=120, offer_date=day, maturity_date=None)], DAY)
        assert ('оферты' in signals[0]['text']) is expected


def test_dedup_and_thresholds():
    row = bond(is_traded=False, is_floater=True, coupon=None, market_yield=40, maturity_date=None)
    signals = risk_signals([row, row], DAY)
    assert sorted(s['type'] for s in signals) == ['coupon_unknown', 'trading', 'yield_warning']
    assert all('12.12.2026' in s['text'] for s in signals)
    assert risk_signals([bond(market_yield=39.99, maturity_date=None)], DAY) == []
