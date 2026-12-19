"""
Pre-trade risk checks.

Every order passes through check_order() BEFORE it reaches the exchange. Brokers run
checks like these so that a typo ("fat finger") or an empty account can't do damage.

check_order() returns None when the order is fine, or {"code": ..., "message": ...}
explaining why it was rejected.

`ctx` is a dict the engine prepares with everything the checks need:
    market_open, last_price, best_bid, best_ask,
    buying_power, owned_qty, available_qty, own_bids, own_asks
"""
from .accounts import fees_for

MAX_ORDER_QTY = 10_000        # shares per order
MAX_ORDER_VALUE = 250_000     # dollars per order
PRICE_BAND = 0.10             # limit/stop prices must be within +-10% of the last price
MARKET_PROTECTION = 0.02      # market orders won't trade more than 2% away from the last price


def _reject(code, message):
    return {'code': code, 'message': message}


def reference_price(order, ctx):
    """The price we expect the order to trade at."""
    if order['type'] in ('LIMIT', 'STOP_LIMIT'):
        return order['limit_price']
    if order['type'] == 'STOP':
        return order['stop_price']
    quote = ctx.get('best_ask') if order['side'] == 'BUY' else ctx.get('best_bid')
    return quote or ctx['last_price']


def cash_needed(order, qty, price):
    """Cash to hold back for a BUY: value + fees (+ a buffer when the final price isn't known)."""
    if order['type'] in ('MARKET', 'STOP'):
        price = price * (1 + MARKET_PROTECTION)
    value = price * qty
    return value + fees_for(value)


def check_order(order, ctx):
    side, kind, qty = order['side'], order['type'], order['qty']
    last = ctx['last_price']

    # 1. The market must be open.
    if not ctx['market_open']:
        return _reject('MARKET_CLOSED', 'The market is closed or trading is paused. '
                                        'Orders are accepted from 09:30 to 16:00 exchange time.')

    # 2. A sensible quantity.
    if qty != int(qty) or qty < 1:
        return _reject('BAD_QUANTITY', 'Quantity must be a whole number of shares, 1 or more.')
    if qty > MAX_ORDER_QTY:
        return _reject('MAX_QUANTITY', f'At most {MAX_ORDER_QTY:,} shares per order.')

    # 3. Prices must be present and inside the band (fat-finger protection).
    low, high = round(last * (1 - PRICE_BAND), 2), round(last * (1 + PRICE_BAND), 2)
    needed = []
    if kind in ('LIMIT', 'STOP_LIMIT'):
        needed.append(('limit_price', 'limit price'))
    if kind in ('STOP', 'STOP_LIMIT'):
        needed.append(('stop_price', 'stop price'))
    for field, label in needed:
        price = order[field]
        if price is None or price <= 0:
            return _reject('BAD_PRICE', f'Enter a {label} above 0.')
        if not low <= price <= high:
            return _reject('PRICE_BAND', f'The {label} {price:.2f} is outside the allowed band '
                                         f'{low:.2f} - {high:.2f} (within 10% of the last price).')

    # 4. Stop orders must sit on the correct side of the market.
    if kind in ('STOP', 'STOP_LIMIT'):
        stop = order['stop_price']
        if side == 'BUY' and stop <= last:
            return _reject('STOP_SIDE', f'A buy stop must be above the last price ({last:.2f}): '
                                        'it triggers when the price rises to it.')
        if side == 'SELL' and stop >= last:
            return _reject('STOP_SIDE', f'A sell stop (stop-loss) must be below the last price ({last:.2f}): '
                                        'it triggers when the price falls to it.')

    # 5. Order size limit.
    price = reference_price(order, ctx)
    value = price * qty
    if value > MAX_ORDER_VALUE:
        return _reject('MAX_VALUE', f'Order value ${value:,.0f} is above the ${MAX_ORDER_VALUE:,} per-order limit.')

    # 6. Enough money to buy / enough shares to sell (no borrowing, no short selling).
    if side == 'BUY':
        need = cash_needed(order, qty, price)
        if need > ctx['buying_power'] + 0.005:
            extra = ' and a 2% price buffer' if kind in ('MARKET', 'STOP') else ''
            return _reject('INSUFFICIENT_FUNDS', f'This order needs about ${need:,.2f} (including fees{extra}) '
                                                 f'but your buying power is ${ctx["buying_power"]:,.2f}.')
    elif qty > ctx['available_qty']:
        reserved = ctx['owned_qty'] - ctx['available_qty']
        note = f', {reserved:,} reserved by open orders' if reserved else ''
        return _reject('INSUFFICIENT_SHARES', f'You can sell at most {ctx["available_qty"]:,} shares '
                                              f'(you own {ctx["owned_qty"]:,}{note}). Short selling is not allowed.')

    # 7. Self-trade prevention: don't let a trader trade with their own resting order.
    if kind in ('MARKET', 'LIMIT'):
        if side == 'BUY':
            limit = order['limit_price'] if kind == 'LIMIT' else float('inf')
            if any(p <= limit for p in ctx['own_asks']):
                return _reject('SELF_TRADE', 'This buy would trade with your own resting sell order. Cancel that order first.')
        else:
            limit = order['limit_price'] if kind == 'LIMIT' else 0.0
            if any(p >= limit for p in ctx['own_bids']):
                return _reject('SELF_TRADE', 'This sell would trade with your own resting buy order. Cancel that order first.')

    return None
