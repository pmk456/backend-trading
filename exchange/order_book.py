"""
Limit order book + matching engine: the heart of every stock exchange.

For each stock the exchange keeps two queues:

    bids   buy orders,  best (highest) price first
    asks   sell orders, best (lowest) price first

Whenever the best bid is >= the best ask, those two orders trade. Orders at the
same price are served first come, first served (by `seq`, their arrival number).
This rule is called PRICE-TIME PRIORITY. The trade happens at the price of the
order that was already waiting in the book (the "resting" order).

A book entry is a small dict:
    {"order_id": "ORD-000012" (None for the market maker), "owner": "ACC-1001",
     "side": "BUY", "price": 178.05, "qty": 100, "seq": 5123}

A MARKET MAKER provides liquidity: it always quotes prices to buy and sell close
to the stock's current (simulated) value, so traders can always find someone to
trade with. Real exchanges have market makers too.
"""
import math

TICK = 0.01                  # prices move in steps of one cent
MARKET_MAKER = 'MARKET_MAKER'
MM_LEVELS = 10               # price levels quoted on each side
MM_HALF_SPREAD = 0.0002      # best bid/ask sit 0.02% either side of the fair price
MM_LEVEL_GAP = 0.0002        # distance between price levels
MM_LOT_VALUE = 20_000        # dollars of stock in one "lot"


def new_book():
    return {'bids': [], 'asks': []}


def entry(order_id, owner, side, price, qty, seq):
    return {'order_id': order_id, 'owner': owner, 'side': side, 'price': round(price, 2), 'qty': qty, 'seq': seq}


def _sort(book):
    book['bids'].sort(key=lambda e: (-e['price'], e['seq']))   # highest price first, then oldest
    book['asks'].sort(key=lambda e: (e['price'], e['seq']))    # lowest price first, then oldest


def add(book, new_entry):
    book['bids' if new_entry['side'] == 'BUY' else 'asks'].append(new_entry)
    _sort(book)


def remove(book, order_id):
    """Take an order out of the book (cancel). Returns the removed entry, or None."""
    for side in ('bids', 'asks'):
        for i, e in enumerate(book[side]):
            if e['order_id'] == order_id:
                return book[side].pop(i)
    return None


def match(book):
    """Trade every crossing bid/ask pair. Returns a list of fills."""
    fills = []
    bids, asks = book['bids'], book['asks']
    while bids and asks and bids[0]['price'] >= asks[0]['price']:
        bid, ask = bids[0], asks[0]
        resting, incoming = (bid, ask) if bid['seq'] < ask['seq'] else (ask, bid)
        qty = min(bid['qty'], ask['qty'])
        fills.append({
            'price': resting['price'],
            'qty': qty,
            'aggressor': incoming['side'],      # who "crossed the spread"
            'buy_order': bid['order_id'], 'buyer': bid['owner'],
            'sell_order': ask['order_id'], 'seller': ask['owner'],
        })
        bid['qty'] -= qty
        ask['qty'] -= qty
        if bid['qty'] == 0:
            bids.pop(0)
        if ask['qty'] == 0:
            asks.pop(0)
    return fills


def refresh_market_maker(book, fair_price, rng, seq):
    """Replace the market maker's quotes with a fresh ladder around `fair_price`."""
    book['bids'] = [e for e in book['bids'] if e['owner'] != MARKET_MAKER]
    book['asks'] = [e for e in book['asks'] if e['owner'] != MARKET_MAKER]

    half_spread = max(TICK, fair_price * MM_HALF_SPREAD)
    best_bid = math.floor((fair_price - half_spread) / TICK) * TICK
    best_ask = math.ceil((fair_price + half_spread) / TICK) * TICK
    gap = max(TICK, round(fair_price * MM_LEVEL_GAP / TICK) * TICK)
    lot = max(1, round(MM_LOT_VALUE / fair_price))

    for level in range(MM_LEVELS):
        book['bids'].append(entry(None, MARKET_MAKER, 'BUY', best_bid - level * gap, rng.randint(1, 6) * lot, seq))
        book['asks'].append(entry(None, MARKET_MAKER, 'SELL', best_ask + level * gap, rng.randint(1, 6) * lot, seq))
    _sort(book)


def depth(book, levels=10):
    """Level 2 market data: total quantity waiting at each of the best price levels."""
    def collect(entries):
        out = []
        for e in entries:
            if out and out[-1]['price'] == e['price']:
                out[-1]['qty'] += e['qty']
                out[-1]['orders'] += 1
            elif len(out) < levels:
                out.append({'price': e['price'], 'qty': e['qty'], 'orders': 1})
            else:
                break
        return out

    return {'bids': collect(book['bids']), 'asks': collect(book['asks'])}


def best_price(book, side):
    entries = book['bids'] if side == 'BUY' else book['asks']
    return entries[0]['price'] if entries else None
