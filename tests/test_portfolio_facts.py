from app.services.portfolio_facts import portfolio_facts


def test_weights_and_privacy():
    row = dict(type='bond', ticker='PRIVATE', name='HIDDEN', value_rub=12345, duration_days=730, ytm=10)
    result = portfolio_facts([row, dict(row, floater=True), dict(row, missing=True)])
    assert result['shock_coverage_pct'] == 50
    assert result['yield_plus_2pp_price_pct'] == -3.64
    assert result['unpriced_or_zero'] == 1
    assert result['largest_position_pct'] == 50
    assert all(x not in str(result) for x in ['PRIVATE', 'HIDDEN', '12345'])


def test_missing_does_not_imply_zero():
    assert portfolio_facts([])['yield_pct'] is None
    facts = portfolio_facts([dict(type='bond', value_rub=100, ytm=0)])
    assert facts['yield_pct'] == 0 and facts['yield_plus_2pp_price_pct'] is None
