"""
The maths behind the Compare page, in plain Python (no numpy needed).

    returns       period-to-period % changes:  r[i] = close[i] / close[i-1] - 1
    volatility    standard deviation of returns, scaled to one year ("annualised")
    max drawdown  the worst fall from a previous peak
    correlation   +1 = always move together, 0 = unrelated, -1 = move opposite
"""
import math

# How many periods of each bar size fit into one trading year (for annualising volatility).
PERIODS_PER_YEAR = {'1m': 252 * 390, '5m': 252 * 78, '15m': 252 * 26, '30m': 252 * 13, '1d': 252}


def align(rows_by_symbol):
    """Keep only the timestamps that every series has, so the lines line up exactly."""
    common = None
    for rows in rows_by_symbol.values():
        times = {r['t'] for r in rows}
        common = times if common is None else common & times
    common = common or set()
    aligned = {s: [r for r in rows if r['t'] in common] for s, rows in rows_by_symbol.items()}
    first = next(iter(aligned.values()), [])
    return [r['t'] for r in first], aligned


def pct_change(values, base):
    return [round((v / base - 1) * 100, 3) for v in values]


def returns(closes):
    return [closes[i] / closes[i - 1] - 1 for i in range(1, len(closes)) if closes[i - 1]]


def volatility(rets, periods_per_year):
    if len(rets) < 2:
        return 0.0
    mean = sum(rets) / len(rets)
    variance = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
    return math.sqrt(variance) * math.sqrt(periods_per_year)


def max_drawdown(closes):
    peak, worst = (closes[0] if closes else 0), 0.0
    for c in closes:
        peak = max(peak, c)
        if peak:
            worst = max(worst, (peak - c) / peak)
    return worst


def correlation(xs, ys):
    n = min(len(xs), len(ys))
    if n < 3:
        return None
    xs, ys = xs[:n], ys[:n]
    mx, my = sum(xs) / n, sum(ys) / n
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if sxx == 0 or syy == 0:
        return None
    return sxy / math.sqrt(sxx * syy)


def correlation_matrix(returns_by_symbol):
    symbols = list(returns_by_symbol)
    matrix = []
    for a in symbols:
        row = []
        for b in symbols:
            r = 1.0 if a == b else correlation(returns_by_symbol[a], returns_by_symbol[b])
            row.append(None if r is None else round(r, 3))
        matrix.append(row)
    return {'symbols': symbols, 'matrix': matrix}


def summary_stats(rows, interval):
    """Headline numbers for one series of candles."""
    if not rows:
        return None
    closes = [r['c'] for r in rows]
    base = rows[0]['o']
    rets = returns(closes)
    return {
        'start_price': base,
        'end_price': closes[-1],
        'change': round(closes[-1] - base, 2),
        'change_pct': round((closes[-1] / base - 1) * 100, 2),
        'high': max(r['h'] for r in rows),
        'low': min(r['l'] for r in rows),
        'volatility_pct': round(volatility(rets, PERIODS_PER_YEAR[interval]) * 100, 2),
        'max_drawdown_pct': round(max_drawdown(closes) * 100, 2),
        'volume': sum(r['v'] for r in rows),
        'points': len(rows),
    }
