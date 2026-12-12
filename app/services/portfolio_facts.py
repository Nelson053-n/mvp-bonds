"""Calculation layer: do not send position names or balances to an LLM."""
from math import isfinite


def portfolio_facts(rows):
    priced = [r for r in rows if not r.get('missing') and (r.get('value_rub') or 0) > 0]
    total = sum(r['value_rub'] for r in priced)
    bonds = [r for r in priced if r.get('type') == 'bond']
    base = sum(r['value_rub'] for r in bonds)
    result = {'positions': len(rows), 'unpriced_or_zero': len(rows) - len(priced),
              'largest_position_pct': round(100 * max(r['value_rub'] for r in priced) / total, 2) if total else None}
    for field, key, scale in [('ytm', 'yield_pct', 1), ('duration_days', 'duration_years', 365)]:
        known = [r for r in bonds if isinstance(r.get(field), (int, float)) and isfinite(r[field])
                 and (field != 'duration_days' or r[field] > 0)]
        value = sum(r['value_rub'] for r in known)
        result[key] = round(sum(r['value_rub'] * r[field] for r in known) / value / scale, 2) if value else None
        result[key + '_coverage_pct'] = round(100 * value / base, 2) if base else None
    # First-order scenario for fixed-rate bonds with effective annual yields.
    eligible = [r for r in bonds if not r.get('floater') and (r.get('duration_days') or 0) > 0
                and r.get('ytm') is not None and r['ytm'] > -100]
    covered = sum(r['value_rub'] for r in eligible)
    result['shock_coverage_pct'] = round(100 * covered / base, 2) if base else None
    result['yield_plus_2pp_price_pct'] = round(-2 * sum(
        r['value_rub'] * r['duration_days'] / 365 / (1 + r['ytm'] / 100)
        for r in eligible) / covered, 2) if covered else None
    return result
