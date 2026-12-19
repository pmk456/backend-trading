"""
Trader accounts: cash, holdings and profit & loss (P&L).

This is the CLEARING AND SETTLEMENT part of the system: after the exchange matches a
trade, apply_fill() moves the money and the shares. Real markets settle one business
day later ("T+1"); in this simulation settlement is instant.

P&L uses the average-cost method:
    unrealized P&L = (last price - average cost) x shares you still hold
    realized P&L   = (sell price - average cost) x shares you sold
    total P&L      = realized + unrealized - fees  (= equity - starting cash)
"""
from .companies import BY_SYMBOL

STARTING_CASH = 100_000.00
FEE_RATE = 0.0005      # brokerage: 0.05% of the order value...
MIN_FEE = 1.00         # ...at least $1...
MAX_FEE = 25.00        # ...and at most $25 per order


def fees_for(value):
    if value <= 0:
        return 0.0
    return round(min(max(value * FEE_RATE, MIN_FEE), MAX_FEE), 2)


def new_account(account_id, name, now):
    return {
        'id': account_id,
        'name': name,
        'created_at': now,
        'cash': STARTING_CASH,
        'starting_cash': STARTING_CASH,
        'holdings': {},          # symbol -> {"qty", "avg_price", "realized_pnl"}
        'realized_pnl': 0.0,
        'fees_paid': 0.0,
        'trades': [],
        'order_ids': [],
        'equity_history': [],    # one point per simulated minute
    }


def apply_fill(account, symbol, side, qty, price, fee, now, order_id, trade_id):
    """Settle one fill: move cash and shares, update average cost and realized P&L."""
    pos = account['holdings'].setdefault(symbol, {'qty': 0, 'avg_price': 0.0, 'realized_pnl': 0.0})
    value = qty * price
    realized = 0.0
    if side == 'BUY':
        pos['avg_price'] = (pos['avg_price'] * pos['qty'] + value) / (pos['qty'] + qty)
        pos['qty'] += qty
        account['cash'] = round(account['cash'] - value - fee, 2)
    else:
        realized = (price - pos['avg_price']) * qty
        pos['qty'] -= qty
        pos['realized_pnl'] += realized
        account['realized_pnl'] += realized
        account['cash'] = round(account['cash'] + value - fee, 2)
        if pos['qty'] == 0:
            pos['avg_price'] = 0.0
    account['fees_paid'] = round(account['fees_paid'] + fee, 2)

    trade = {
        'id': trade_id, 'time': now, 'order_id': order_id, 'symbol': symbol, 'side': side,
        'qty': qty, 'price': price, 'value': round(value, 2), 'fee': fee, 'realized_pnl': round(realized, 2),
    }
    account['trades'].append(trade)
    return trade


def equity(account, prices):
    return account['cash'] + sum(pos['qty'] * prices[s] for s, pos in account['holdings'].items())


def summary(account, prices):
    """Everything the Portfolio page shows, valued at the latest prices."""
    holdings = []
    for symbol, pos in account['holdings'].items():
        if pos['qty'] <= 0:
            continue
        last = prices[symbol]
        value = pos['qty'] * last
        cost = pos['qty'] * pos['avg_price']
        holdings.append({
            'symbol': symbol,
            'name': BY_SYMBOL[symbol]['name'],
            'sector': BY_SYMBOL[symbol]['sector'],
            'qty': pos['qty'],
            'avg_price': round(pos['avg_price'], 4),
            'last': last,
            'value': round(value, 2),
            'cost': round(cost, 2),
            'unrealized_pnl': round(value - cost, 2),
            'unrealized_pct': round((value / cost - 1) * 100, 2) if cost else 0.0,
            'realized_pnl': round(pos['realized_pnl'], 2),
        })

    market_value = sum(h['value'] for h in holdings)
    total_equity = account['cash'] + market_value
    for h in holdings:
        h['weight_pct'] = round(h['value'] / total_equity * 100, 2) if total_equity else 0.0
    holdings.sort(key=lambda h: -h['value'])

    by_sector = {}
    for h in holdings:
        by_sector[h['sector']] = by_sector.get(h['sector'], 0) + h['value']

    unrealized = sum(h['unrealized_pnl'] for h in holdings)
    total_pnl = total_equity - account['starting_cash']
    return {
        'id': account['id'],
        'name': account['name'],
        'created_at': account['created_at'],
        'starting_cash': account['starting_cash'],
        'cash': round(account['cash'], 2),
        'market_value': round(market_value, 2),
        'equity': round(total_equity, 2),
        'unrealized_pnl': round(unrealized, 2),
        'realized_pnl': round(account['realized_pnl'], 2),
        'fees_paid': round(account['fees_paid'], 2),
        'total_pnl': round(total_pnl, 2),
        'total_return_pct': round(total_pnl / account['starting_cash'] * 100, 3),
        'holdings': holdings,
        'sectors': [{'sector': k, 'value': round(v, 2)} for k, v in sorted(by_sector.items(), key=lambda kv: -kv[1])],
        'trade_count': len(account['trades']),
    }
