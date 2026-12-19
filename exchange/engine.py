"""
The exchange engine: connects every part of the trading system.

An order's journey, top to bottom:

    Order ticket (React) --POST /api/orders/--> views.orders --> place_order()
      1. place_order()          ORDER MANAGEMENT SYSTEM (OMS): create and record the order
      2. risk.check_order()     PRE-TRADE RISK: money, shares, price band, market hours...
      3. order_book.match()     MATCHING ENGINE: price-time priority
      4. _fill_order()          CLEARING & SETTLEMENT: accounts.apply_fill moves cash + shares
      5. accounts.summary()     PORTFOLIO & P&L (the Portfolio page)

A background thread calls tick() once per real second. Each tick moves the simulated
exchange clock forward by `speed` seconds, in small steps. Every step:
    moves every price (market_data.move_price), records candles and the trade tape,
    refreshes the market maker's quotes, fills resting limit orders and triggers stops.
At 16:00 the closing bell rings: day orders expire, and a few seconds later the next
trading day opens with an overnight price gap.

Everything lives in the STATE dict, in memory. Every function that reads or changes
STATE holds LOCK, because the ticker thread and web requests run at the same time.
"""
import logging
import math
import random
import threading
import time as real_time
from collections import deque
from datetime import datetime, timedelta

from django.conf import settings

from . import accounts, analytics, risk
from . import market_data as md
from . import order_book as ob
from .companies import BY_SYMBOL, COMPANIES, SYMBOLS

logger = logging.getLogger(__name__)

INDEX_SYMBOL = 'SIM12'
INDEX_NAME = 'SIM-12 Index'      # equal-weighted index of all 12 stocks, 1000 = one year ago

TICK_SECONDS = 1.0               # real seconds between ticks
STEP_SECONDS = 15                # largest simulated step inside one tick
START_MINUTES = 60               # the simulation starts 60 minutes after the opening bell (10:30)
CLOSED_PAUSE_TICKS = 8           # real seconds the market stays closed before the next day opens
EVENT_EVERY_SECONDS = 45 * 60    # on average one random market event every 45 simulated minutes
MAX_SPEED = 600
MAX_COMPARE = 6
MAX_SNAPSHOT = 13
MAX_OVERLAY_LINES = 8
MAX_ACCOUNTS = 500

OPEN_STATUSES = ('OPEN', 'PARTIALLY_FILLED', 'TRIGGER_PENDING')
ORDER_TYPES = ('MARKET', 'LIMIT', 'STOP', 'STOP_LIMIT')
SIDES = ('BUY', 'SELL')
TIFS = ('DAY', 'GTC', 'IOC')
RANGE_DAYS = {'1D': 1, '5D': 5, '1M': 22, '3M': 63, '6M': 126, '1Y': 252}

# The demo account starts with a few shares so the Portfolio page has something to show.
DEMO_PORTFOLIO = [('GOOGL', 40), ('AMZN', 30), ('INFY', 400), ('MSFT', 10)]

# Random market events. They describe simulated order flow, not real company news.
GOOD_EVENTS = [
    'Block buy of {shares} shares prints in {symbol}',
    'Momentum traders pile into {symbol}',
    'Buy program lifts {symbol} on heavy volume',
    '{symbol} breaks above its intraday range',
    'Short sellers rush to cover in {symbol}',
]
BAD_EVENTS = [
    'Block sale of {shares} shares hits {symbol}',
    'Profit-taking drags {symbol} lower',
    'Sell program pushes {symbol} down on heavy volume',
    '{symbol} slips below its intraday range',
    'Stop-loss orders cascade in {symbol}',
]

LOCK = threading.RLock()
STATE = {}
_ticker_thread = None


class NotFound(Exception):
    """Unknown symbol, account or order (the API answers 404)."""


# ===========================================================================
# Start-up and the market clock
# ===========================================================================

def reset(seed=None, speed=None, today=None, demo=True):
    """Build a fresh exchange: one year of price history, empty books, a demo account."""
    with LOCK:
        rng = random.Random(seed)
        today = today or md.latest_trading_day(datetime.now().date())
        daily, intraday = md.generate_history(rng, today, START_MINUTES)

        STATE.clear()
        STATE.update({
            'rng': rng,
            'clock': md.session_open(today) + timedelta(minutes=START_MINUTES),
            'speed': speed or getattr(settings, 'MARKET_SPEED', 10),
            'paused': False,
            'session': 'OPEN',
            'closed_ticks': 0,
            'daily': daily,          # symbol -> completed daily candles
            'intraday': intraday,    # symbol -> 1-minute candles (last INTRADAY_DAYS days)
            'stocks': {},            # symbol -> live quote fields
            'books': {},             # symbol -> order book
            'tape': {},              # symbol -> latest trades ("time and sales")
            'index_base': {},
            'orders': {},
            'stops': [],             # ids of stop orders waiting for their trigger price
            'accounts': {},
            'news': deque(maxlen=50),
            'audit': deque(maxlen=500),
            'seq': 0,
            'counters': {},
            'stats': {'orders': 0, 'rejected': 0, 'fills': 0, 'traded_value': 0.0, 'ticks': 0, 'sessions': 1},
            'started_at': real_time.time(),
        })

        today_label = today.isoformat()
        for c in COMPANIES:
            s = c['symbol']
            todays = [x for x in intraday[s] if x['t'].startswith(today_label)]
            last = todays[-1]['c']
            STATE['stocks'][s] = {
                'price': last,                     # "fair" price that the random walk moves
                'last': last,                      # last traded price (rounded to cents)
                'prev_close': daily[s][-1]['c'],
                'open': todays[0]['o'],
                'high': max(x['h'] for x in todays),
                'low': min(x['l'] for x in todays),
                'volume': sum(x['v'] for x in todays),
            }
            STATE['books'][s] = ob.new_book()
            ob.refresh_market_maker(STATE['books'][s], last, rng, _next_seq())
            STATE['tape'][s] = deque(maxlen=40)
            STATE['index_base'][s] = daily[s][0]['c']

        _log('SYSTEM', f'Exchange started: {len(COMPANIES)} listed stocks, one year of simulated history, '
                       f'speed {STATE["speed"]}x.')
        _news(None, 'Simulated trading session in progress. All prices are generated, not real market data.')

        demo_account = create_account('Demo Trader')
        if demo:
            for symbol, qty in DEMO_PORTFOLIO:
                place_order({'account_id': demo_account['id'], 'symbol': symbol, 'side': 'BUY',
                             'type': 'MARKET', 'qty': qty})


def ensure_started():
    """Create the market on the first API request and start the ticker thread once."""
    global _ticker_thread
    with LOCK:
        if not STATE:
            seed = getattr(settings, 'MARKET_SEED', None)
            reset(seed=int(seed) if seed is not None else None)
        if _ticker_thread is None and getattr(settings, 'MARKET_AUTOTICK', True):
            _ticker_thread = threading.Thread(target=_run_ticker, name='market-ticker', daemon=True)
            _ticker_thread.start()


def _run_ticker():
    while True:
        real_time.sleep(TICK_SECONDS)
        try:
            tick(TICK_SECONDS)
        except Exception:
            logger.exception('Market tick failed')


def tick(real_seconds=TICK_SECONDS):
    """Advance the exchange by `speed x real_seconds` simulated seconds."""
    with LOCK:
        STATE['stats']['ticks'] += 1
        if STATE['paused']:
            return
        if STATE['session'] == 'CLOSED':
            STATE['closed_ticks'] += 1
            if STATE['closed_ticks'] >= CLOSED_PAUSE_TICKS:
                _open_next_session()
            return

        to_go = STATE['speed'] * real_seconds
        while to_go > 1e-6:
            clock = STATE['clock']
            close = md.session_close(clock.date())
            next_minute = clock.replace(second=0, microsecond=0) + timedelta(minutes=1)
            seconds = min(STEP_SECONDS, to_go, (next_minute - clock).total_seconds(),
                          (close - clock).total_seconds())
            if seconds > 0:
                _step(seconds)
                to_go -= seconds
            if STATE['clock'] >= close:
                _close_session()
                return


def _step(seconds):
    """One small slice of simulated time: move every stock and run the matching engine."""
    rng = STATE['rng']
    start = STATE['clock']
    label = md.minute_label(start)
    minute_of_session = int((start - md.session_open(start.date())).total_seconds() // 60)
    STATE['clock'] = start + timedelta(seconds=seconds)

    shocks = md.random_shocks(rng)
    for c in COMPANIES:
        s = c['symbol']
        stock = STATE['stocks'][s]
        before = stock['last']
        stock['price'] = md.move_price(stock['price'], c, seconds, shocks[s])
        volume = md.traded_volume(c, seconds, minute_of_session, rng)
        _print_trade(s, stock['price'], volume, 'BUY' if stock['price'] >= before else 'SELL', 'market', label)
        _reprice_book(s, label)

    if rng.random() < seconds / EVENT_EVERY_SECONDS:
        _random_event()
    if STATE['clock'].second == 0:
        _snapshot_equity(label)


def _close_session():
    STATE['session'] = 'CLOSED'
    STATE['closed_ticks'] = 0
    day = STATE['clock'].date().isoformat()
    for s in SYMBOLS:
        st = STATE['stocks'][s]
        STATE['daily'][s].append({'t': day, 'o': st['open'], 'h': st['high'], 'l': st['low'],
                                  'c': st['last'], 'v': st['volume']})
    expired = 0
    for order in STATE['orders'].values():
        if order['status'] in OPEN_STATUSES and order['tif'] == 'DAY':
            _take_out_of_market(order)
            order.update(status='EXPIRED', reason='Day order expired at the closing bell.', updated_at=_now())
            expired += 1
    _snapshot_equity(md.minute_label(STATE['clock']))
    index = _index_quote()
    _log('SESSION', f'Closing bell. {expired} day order(s) expired.')
    _news(None, f'Closing bell: the SIM-12 index ends the day at {index["value"]:,.2f} ({index["change_pct"]:+.2f}%).',
          index['change_pct'])


def _open_next_session():
    rng = STATE['rng']
    day = md.next_trading_day(STATE['clock'].date())
    STATE['clock'] = md.session_open(day)
    STATE['session'] = 'OPEN'
    STATE['stats']['sessions'] += 1
    label = md.minute_label(STATE['clock'])
    for c in COMPANIES:
        s = c['symbol']
        st = STATE['stocks'][s]
        st['prev_close'] = st['last']
        st['price'] = md.overnight_gap(st['price'], c, rng)
        opening = round(st['price'], 2)
        st.update(open=opening, high=opening, low=opening, volume=0)
        STATE['tape'][s].clear()
        _print_trade(s, opening, 0, 'BUY', 'market', label)      # the opening print
        _reprice_book(s, label)                                  # an overnight gap can trigger stops
    _trim_intraday(day)
    _log('SESSION', f'Opening bell for {day:%A %d %b %Y}.')
    _news(None, f'Opening bell: trading opens for {day:%A %d %b %Y}.')


def _trim_intraday(today):
    """Keep only the last INTRADAY_DAYS days of 1-minute candles."""
    cutoff = md.previous_trading_days(today, md.INTRADAY_DAYS)[0].isoformat()
    for s in SYMBOLS:
        candles = STATE['intraday'][s]
        i = 0
        while i < len(candles) and candles[i]['t'] < cutoff:
            i += 1
        del candles[:i]


# ===========================================================================
# Prices, the order book and fills
# ===========================================================================

def _print_trade(symbol, price, qty, side, source, label=None):
    """Record a trade: last price, day high/low/volume, the minute candle and the tape."""
    stock = STATE['stocks'][symbol]
    price = round(price, 2)
    stock['last'] = price
    stock['high'] = max(stock['high'], price)
    stock['low'] = min(stock['low'], price)
    stock['volume'] += qty
    md.add_to_candles(STATE['intraday'][symbol], label or md.minute_label(STATE['clock']), price, qty)
    if qty > 0:
        STATE['tape'][symbol].appendleft({'time': STATE['clock'].strftime('%H:%M:%S'), 'price': price,
                                          'qty': qty, 'side': side, 'source': source})


def _reprice_book(symbol, label=None):
    """New market-maker quotes around the current price, then match and check stops."""
    book = STATE['books'][symbol]
    ob.refresh_market_maker(book, STATE['stocks'][symbol]['price'], STATE['rng'], _next_seq())
    _handle_fills(symbol, ob.match(book), label)
    _check_stops(symbol)


def _handle_fills(symbol, fills, label=None):
    for f in fills:
        _print_trade(symbol, f['price'], f['qty'], f['aggressor'], 'platform', label)
        if f['buy_order']:
            _fill_order(f['buy_order'], f['qty'], f['price'])
        if f['sell_order']:
            _fill_order(f['sell_order'], f['qty'], f['price'])


def _fill_order(order_id, qty, price):
    """Clearing & settlement for one side of a trade."""
    order = STATE['orders'][order_id]
    account = STATE['accounts'][order['account_id']]
    order['filled_qty'] += qty
    order['filled_value'] += qty * price
    order['avg_fill_price'] = round(order['filled_value'] / order['filled_qty'], 4)
    # Fees are charged per order (minimum $1 once), so charge only the increase.
    fee = round(accounts.fees_for(order['filled_value']) - order['fees'], 2)
    order['fees'] = round(order['fees'] + fee, 2)
    order['status'] = 'FILLED' if order['filled_qty'] >= order['qty'] else 'PARTIALLY_FILLED'
    order['updated_at'] = _now()
    accounts.apply_fill(account, order['symbol'], order['side'], qty, price, fee, _now(), order_id, _next_id('TRD'))
    STATE['stats']['fills'] += 1
    STATE['stats']['traded_value'] += qty * price
    _log('FILL', f'{order_id} {order["side"]} {qty:,} {order["symbol"]} @ {price:.2f} '
                 f'({order["filled_qty"]:,}/{order["qty"]:,} filled)', account['id'])


def _route_to_book(order):
    """Send an accepted order to the matching engine."""
    symbol = order['symbol']
    book = STATE['books'][symbol]
    if order['type'] in ('MARKET', 'STOP'):
        # A market order is a limit order at a "protection" price, and never waits in the book.
        last = STATE['stocks'][symbol]['last']
        factor = 1 + risk.MARKET_PROTECTION if order['side'] == 'BUY' else 1 - risk.MARKET_PROTECTION
        price, immediate = last * factor, True
    else:
        price, immediate = order['limit_price'], order['tif'] == 'IOC'

    order['status'] = 'OPEN' if order['filled_qty'] == 0 else 'PARTIALLY_FILLED'
    ob.add(book, ob.entry(order['id'], order['account_id'], order['side'], price,
                          order['qty'] - order['filled_qty'], _next_seq()))
    _handle_fills(symbol, ob.match(book))

    if immediate and ob.remove(book, order['id']):
        order.update(status='CANCELLED', updated_at=_now(),
                     reason='Unfilled quantity cancelled: market and IOC orders never wait in the book.')
        _log('CANCEL', f'{order["id"]}: {order["qty"] - order["filled_qty"]:,} unfilled shares cancelled (IOC).',
             order['account_id'])


def _check_stops(symbol):
    """Stop orders wake up when the last price reaches their stop price."""
    last = STATE['stocks'][symbol]['last']
    for order_id in list(STATE['stops']):
        order = STATE['orders'][order_id]
        if order['symbol'] != symbol:
            continue
        hit = last >= order['stop_price'] if order['side'] == 'BUY' else last <= order['stop_price']
        if hit:
            STATE['stops'].remove(order_id)
            order['triggered_at'] = _now()
            kind = 'market order' if order['type'] == 'STOP' else f'limit order at {order["limit_price"]:.2f}'
            _log('STOP_TRIGGERED', f'{order_id} stop {order["stop_price"]:.2f} reached (last {last:.2f}): '
                                   f'sent as a {kind}.', order['account_id'])
            _route_to_book(order)


def _take_out_of_market(order):
    if order['status'] == 'TRIGGER_PENDING':
        if order['id'] in STATE['stops']:
            STATE['stops'].remove(order['id'])
    else:
        ob.remove(STATE['books'][order['symbol']], order['id'])


def _random_event():
    rng = STATE['rng']
    company = rng.choice(COMPANIES)
    pct = rng.uniform(1.0, 3.0) * rng.choice((1, -1))
    template = rng.choice(GOOD_EVENTS if pct > 0 else BAD_EVENTS)
    headline = template.format(symbol=company['symbol'], shares=f'{rng.randint(4, 40) * 50_000:,}')
    _shock(company['symbol'], pct)
    _news(company['symbol'], headline, pct)
    _log('EVENT', f'{headline} ({pct:+.2f}%)')


def _shock(symbol, pct):
    """Jump a stock's price by `pct` percent at once (news, crash, rally)."""
    stock = STATE['stocks'][symbol]
    stock['price'] *= 1 + pct / 100
    block = int(BY_SYMBOL[symbol]['avg_volume'] * 0.002)
    _print_trade(symbol, stock['price'], block, 'BUY' if pct > 0 else 'SELL', 'market')
    _reprice_book(symbol)


def _snapshot_equity(label):
    prices = _prices()
    for account in STATE['accounts'].values():
        history = account['equity_history']
        point = {'t': label, 'equity': round(accounts.equity(account, prices), 2)}
        if history and history[-1]['t'] == label:
            history[-1] = point
        else:
            history.append(point)
        if len(history) > 6000:
            del history[:1000]


# ===========================================================================
# Orders (the OMS)
# ===========================================================================

def place_order(data):
    with LOCK:
        order = _order_from_request(data)
        account = _get_account(order['account_id'])
        order['id'] = _next_id('ORD')
        STATE['orders'][order['id']] = order
        account['order_ids'].append(order['id'])
        STATE['stats']['orders'] += 1

        problem = risk.check_order(order, _risk_context(order, account))
        if problem:
            order.update(status='REJECTED', reason=problem['message'], reject_code=problem['code'])
            STATE['stats']['rejected'] += 1
            _log('RISK_REJECT', f'{order["id"]} rejected ({problem["code"]}): {problem["message"]}', account['id'])
            return dict(order)

        _log('ORDER', f'{order["id"]} accepted: {_describe(order)}', account['id'])
        if order['type'] in ('STOP', 'STOP_LIMIT'):
            order['status'] = 'TRIGGER_PENDING'
            STATE['stops'].append(order['id'])
        else:
            _route_to_book(order)
        return dict(order)


def preview_order(data):
    """Run the risk checks and cost estimate without sending the order."""
    with LOCK:
        order = _order_from_request(data)
        account = _get_account(order['account_id'])
        ctx = _risk_context(order, account)
        problem = risk.check_order(order, ctx)
        qty = order['qty'] if order['qty'] > 0 else 0
        price = risk.reference_price(order, ctx) or ctx['last_price']
        value = round(price * qty, 2)
        fees = accounts.fees_for(value)
        buy = order['side'] == 'BUY'
        last = ctx['last_price']
        return {
            'ok': problem is None,
            'problem': problem,
            'reference_price': price,
            'value': value,
            'fees': fees,
            'total': round(value + fees if buy else value - fees, 2),
            'cash_needed': round(risk.cash_needed(order, qty, price), 2) if buy else 0,
            'buying_power': ctx['buying_power'],
            'owned_qty': ctx['owned_qty'],
            'available_qty': ctx['available_qty'],
            'last_price': last,
            'best_bid': ctx['best_bid'],
            'best_ask': ctx['best_ask'],
            'band': [round(last * (1 - risk.PRICE_BAND), 2), round(last * (1 + risk.PRICE_BAND), 2)],
        }


def cancel_order(order_id, account_id):
    with LOCK:
        order = _get_order(order_id, account_id)
        if order['status'] not in OPEN_STATUSES:
            raise ValueError(f'Order {order_id} is {order["status"]} and can no longer be cancelled.')
        _take_out_of_market(order)
        order.update(status='CANCELLED', reason='Cancelled by the trader.', updated_at=_now())
        _log('CANCEL', f'{order_id} cancelled by the trader.', account_id)
        return dict(order)


def modify_order(order_id, account_id, changes):
    """Cancel/replace: change quantity or price. The order loses its place in the queue."""
    with LOCK:
        order = _get_order(order_id, account_id)
        account = _get_account(account_id)
        if order['status'] not in OPEN_STATUSES:
            raise ValueError(f'Order {order_id} is {order["status"]} and can no longer be changed.')

        updated = dict(order)
        if changes.get('qty') not in (None, ''):
            updated['qty'] = _number(changes['qty'], 'qty')
        if order['type'] in ('LIMIT', 'STOP_LIMIT') and changes.get('limit_price') not in (None, ''):
            updated['limit_price'] = _price(changes['limit_price'])
        if order['type'] in ('STOP', 'STOP_LIMIT') and changes.get('stop_price') not in (None, ''):
            updated['stop_price'] = _price(changes['stop_price'])
        if updated['qty'] <= order['filled_qty']:
            raise ValueError(f'The new quantity must be more than the {order["filled_qty"]:,} shares already filled.')

        remaining = dict(updated, qty=updated['qty'] - order['filled_qty'])
        problem = risk.check_order(remaining, _risk_context(remaining, account, ignore_id=order_id))
        if problem:
            raise ValueError(problem['message'])

        pending = order['status'] == 'TRIGGER_PENDING'
        if not pending:
            ob.remove(STATE['books'][order['symbol']], order_id)
        order.update(qty=updated['qty'], limit_price=updated['limit_price'], stop_price=updated['stop_price'],
                     updated_at=_now())
        _log('MODIFY', f'{order_id} modified: {_describe(order)}', account_id)
        if not pending:
            _route_to_book(order)
        return dict(order)


def get_order(order_id, account_id):
    with LOCK:
        return dict(_get_order(order_id, account_id))


def list_orders(account_id, status='all'):
    with LOCK:
        account = _get_account(account_id)
        rows = [dict(STATE['orders'][oid]) for oid in reversed(account['order_ids'])]
        if status == 'open':
            rows = [o for o in rows if o['status'] in OPEN_STATUSES]
        return rows[:500]


def _order_from_request(data):
    """Turn the JSON sent by the order ticket into a clean order dict (or raise ValueError)."""
    symbol = _symbol(data.get('symbol'))
    side = str(data.get('side', '')).upper()
    kind = str(data.get('type') or 'MARKET').upper()
    tif = str(data.get('tif') or 'DAY').upper()
    if side not in SIDES:
        raise ValueError('side must be BUY or SELL.')
    if kind not in ORDER_TYPES:
        raise ValueError(f'type must be one of: {", ".join(ORDER_TYPES)}.')
    if tif not in TIFS:
        raise ValueError(f'tif must be one of: {", ".join(TIFS)}.')
    if kind == 'MARKET':
        tif = 'IOC'
    if kind in ('STOP', 'STOP_LIMIT') and tif == 'IOC':
        raise ValueError('Stop orders wait for their trigger, so they must be DAY or GTC.')

    now = _now()
    return {
        'id': None,
        'account_id': str(data.get('account_id') or ''),
        'symbol': symbol, 'side': side, 'type': kind, 'tif': tif,
        'qty': _number(data.get('qty'), 'qty'),
        'limit_price': _price(data.get('limit_price')) if kind in ('LIMIT', 'STOP_LIMIT') else None,
        'stop_price': _price(data.get('stop_price')) if kind in ('STOP', 'STOP_LIMIT') else None,
        'filled_qty': 0, 'filled_value': 0.0, 'avg_fill_price': None, 'fees': 0.0,
        'status': 'NEW', 'reason': '', 'reject_code': None,
        'created_at': now, 'updated_at': now, 'triggered_at': None,
    }


def _risk_context(order, account, ignore_id=None):
    """Everything risk.check_order() needs to know about the market and the account."""
    symbol = order['symbol']
    book = STATE['books'][symbol]
    reserved_cash, open_orders = _reserved_cash(account, ignore_id)
    owned = account['holdings'].get(symbol, {}).get('qty', 0)
    reserved_shares = sum(o['qty'] - o['filled_qty'] for o in open_orders
                          if o['symbol'] == symbol and o['side'] == 'SELL')
    resting = [o for o in open_orders if o['symbol'] == symbol and o['status'] != 'TRIGGER_PENDING'
               and o['type'] in ('LIMIT', 'STOP_LIMIT')]
    return {
        'market_open': STATE['session'] == 'OPEN' and not STATE['paused'],
        'last_price': STATE['stocks'][symbol]['last'],
        'best_bid': ob.best_price(book, 'BUY'),
        'best_ask': ob.best_price(book, 'SELL'),
        'buying_power': round(account['cash'] - reserved_cash, 2),
        'owned_qty': owned,
        'available_qty': owned - reserved_shares,
        'own_bids': [o['limit_price'] for o in resting if o['side'] == 'BUY'],
        'own_asks': [o['limit_price'] for o in resting if o['side'] == 'SELL'],
    }


def _reserved_cash(account, ignore_id=None):
    """Cash held back for open buy orders, so the same dollars can't be spent twice."""
    open_orders = [STATE['orders'][oid] for oid in account['order_ids']
                   if oid != ignore_id and STATE['orders'][oid]['status'] in OPEN_STATUSES]
    reserved = sum(risk.cash_needed(o, o['qty'] - o['filled_qty'], risk.reference_price(o, {}))
                   for o in open_orders if o['side'] == 'BUY')
    return reserved, open_orders


def _describe(order):
    text = f'{order["side"]} {order["qty"]:,} {order["symbol"]} {order["type"].replace("_", " ")}'
    if order['stop_price'] is not None:
        text += f' stop {order["stop_price"]:.2f}'
    if order['limit_price'] is not None:
        text += f' limit {order["limit_price"]:.2f}'
    return f'{text} ({order["tif"]})'


# ===========================================================================
# Accounts
# ===========================================================================

def create_account(name):
    with LOCK:
        name = ' '.join(str(name or '').split())[:40]
        if len(name) < 2:
            raise ValueError('Please enter a name with at least 2 characters.')
        if len(STATE['accounts']) >= MAX_ACCOUNTS:
            raise ValueError('The exchange has reached its account limit.')
        account_id = f'ACC-{1000 + len(STATE["accounts"])}'
        account = accounts.new_account(account_id, name, _now())
        account['equity_history'].append({'t': md.minute_label(STATE['clock']), 'equity': account['cash']})
        STATE['accounts'][account_id] = account
        _log('ACCOUNT', f'{account_id} opened for {name} with ${account["cash"]:,.0f} of virtual cash.', account_id)
        return _account_row(account)


def list_accounts():
    """All accounts, best equity first: the leaderboard."""
    with LOCK:
        rows = sorted((_account_row(a) for a in STATE['accounts'].values()), key=lambda r: -r['equity'])
        for rank, row in enumerate(rows, 1):
            row['rank'] = rank
        return rows


def account_detail(account_id):
    with LOCK:
        account = _get_account(account_id)
        data = accounts.summary(account, _prices())
        reserved, open_orders = _reserved_cash(account)
        data['buying_power'] = round(account['cash'] - reserved, 2)
        data['reserved_cash'] = round(reserved, 2)
        data['open_orders'] = len(open_orders)
        for h in data['holdings']:
            st = STATE['stocks'][h['symbol']]
            h['day_change_pct'] = round((st['last'] / st['prev_close'] - 1) * 100, 2)
        data['equity_history'] = _sample(account['equity_history'], 400)
        return data


def account_trades(account_id):
    with LOCK:
        account = _get_account(account_id)
        return [dict(t) for t in reversed(account['trades'][-300:])]


def _account_row(account):
    equity = accounts.equity(account, _prices())
    pnl = equity - account['starting_cash']
    return {
        'id': account['id'], 'name': account['name'], 'created_at': account['created_at'],
        'equity': round(equity, 2), 'total_pnl': round(pnl, 2),
        'total_return_pct': round(pnl / account['starting_cash'] * 100, 3),
        'trades': len(account['trades']),
        'positions': sum(1 for p in account['holdings'].values() if p['qty'] > 0),
    }


# ===========================================================================
# Market data for the UI
# ===========================================================================

def market_snapshot():
    with LOCK:
        quotes = []
        for s in SYMBOLS:
            q = _quote(s)
            q['sparkline'] = _sparkline(s)
            quotes.append(q)
        closed = STATE['session'] == 'CLOSED'
        return {
            'clock': STATE['clock'].isoformat(timespec='seconds'),
            'today': STATE['clock'].date().isoformat(),
            'session': 'PAUSED' if STATE['paused'] else STATE['session'],
            'speed': STATE['speed'],
            'paused': STATE['paused'],
            'reopens_in': max(0, CLOSED_PAUSE_TICKS - STATE['closed_ticks']) if closed else None,
            'next_open': md.next_trading_day(STATE['clock'].date()).isoformat() if closed else None,
            'index': _index_quote(),
            'breadth': {
                'advancers': sum(1 for q in quotes if q['change'] > 0),
                'decliners': sum(1 for q in quotes if q['change'] < 0),
                'unchanged': sum(1 for q in quotes if q['change'] == 0),
            },
            'quotes': quotes,
            'news': list(STATE['news'])[:20],
            'intraday_days': _intraday_days(),
            'first_day': STATE['daily'][SYMBOLS[0]][0]['t'],
        }


def stock_detail(symbol):
    with LOCK:
        symbol = _symbol(symbol)
        company = BY_SYMBOL[symbol]
        quote = _quote(symbol)
        year = _daily_with_today(symbol)[-252:]
        month = year[-22:-1] or year
        return {
            **quote,
            'about': company['about'],
            'stats': {
                'market_cap': quote['market_cap'],
                'pe_ratio': round(quote['price'] / company['eps'], 2),
                'eps': company['eps'],
                'week52_high': max(r['h'] for r in year),
                'week52_low': min(r['l'] for r in year),
                'avg_volume': int(sum(r['v'] for r in month) / len(month)),
                'shares_outstanding': company['shares'],
            },
            'depth': ob.depth(STATE['books'][symbol], 10),
            'tape': list(STATE['tape'][symbol])[:30],
        }


def stock_candles(symbol, range_name=None, start=None, end=None):
    with LOCK:
        symbol = _symbol(symbol, allow_index=True)
        start, end, label = _resolve_range(range_name, start, end)
        interval = _pick_interval(start, end)
        return {'symbol': symbol, 'range': label, 'start': start, 'end': end, 'interval': interval,
                'candles': _rows(symbol, start, end, interval)}


# ===========================================================================
# Comparison: performance, day vs day, point in time
# ===========================================================================

def compare(symbols, range_name=None, start=None, end=None):
    """Several stocks over the same period, rebased to % change so they share one axis."""
    with LOCK:
        symbols = _symbol_list(symbols, MAX_COMPARE)
        start, end, label = _resolve_range(range_name, start, end)
        interval = _pick_interval(start, end)
        times, aligned = analytics.align({s: _rows(s, start, end, interval) for s in symbols})
        series = []
        for s in symbols:
            rows = aligned[s]
            closes = [r['c'] for r in rows]
            series.append({
                'symbol': s,
                'name': _name(s),
                'closes': closes,
                'pct': analytics.pct_change(closes, rows[0]['o']) if rows else [],
                'stats': analytics.summary_stats(rows, interval),
            })
        correlation = analytics.correlation_matrix({x['symbol']: analytics.returns(x['closes']) for x in series})
        return {'range': label, 'start': start, 'end': end, 'interval': interval, 'times': times,
                'series': series, 'correlation': correlation}


def day_overlay(symbols, days, interval=5):
    """The same stock(s) on different days, drawn against the time of day."""
    with LOCK:
        symbols = _symbol_list(symbols, MAX_COMPARE)
        try:
            interval = int(interval)
        except (TypeError, ValueError):
            raise ValueError('interval must be 1, 5, 15 or 30 (minutes).') from None
        if interval not in (1, 5, 15, 30):
            raise ValueError('interval must be 1, 5, 15 or 30 (minutes).')

        available = _intraday_days()
        parts = days.split(',') if isinstance(days, str) else list(days or [])
        day_list = list(dict.fromkeys(d.strip() for d in parts if d and d.strip())) or available[-2:]
        for d in day_list:
            if d not in available:
                raise ValueError(f'No minute data for {d}. Pick a trading day from {available[0]} to {available[-1]}.')
        if len(symbols) * len(day_list) > MAX_OVERLAY_LINES:
            raise ValueError(f'That would draw {len(symbols) * len(day_list)} lines. '
                             f'Keep symbols x days at {MAX_OVERLAY_LINES} or fewer.')

        times = md.session_times(interval)
        today = STATE['clock'].date().isoformat()
        lines = []
        for s in symbols:
            for d in day_list:
                rows = _rows(s, d, d, f'{interval}m')
                if not rows:
                    continue
                by_time = {r['t'][11:]: r for r in rows}
                base = rows[0]['o']
                high, low = max(r['h'] for r in rows), min(r['l'] for r in rows)
                lines.append({
                    'symbol': s, 'name': _name(s), 'day': d,
                    'pct': [round((by_time[t]['c'] / base - 1) * 100, 3) if t in by_time else None for t in times],
                    'price': [by_time[t]['c'] if t in by_time else None for t in times],
                    'stats': {
                        'open': base, 'close': rows[-1]['c'], 'high': high, 'low': low,
                        'change_pct': round((rows[-1]['c'] / base - 1) * 100, 2),
                        'range_pct': round((high - low) / base * 100, 2),
                        'volume': sum(r['v'] for r in rows),
                        'complete': d != today or STATE['session'] == 'CLOSED',
                    },
                })
        return {'interval': interval, 'times': times, 'days': day_list, 'symbols': symbols, 'lines': lines}


def snapshot_compare(symbols, a, b):
    """Every chosen stock's price at moment A and moment B, and the change between them."""
    with LOCK:
        symbols = _symbol_list(symbols, MAX_SNAPSHOT)
        a, b = _moment(a, 'Time A'), _moment(b, 'Time B')
        rows = []
        for s in symbols:
            price_a, when_a = _price_at(s, a)
            price_b, when_b = _price_at(s, b)
            rows.append({
                'symbol': s, 'name': _name(s),
                'price_a': price_a, 'as_of_a': when_a,
                'price_b': price_b, 'as_of_b': when_b,
                'change': round(price_b - price_a, 2),
                'change_pct': round((price_b / price_a - 1) * 100, 2),
            })
        return {'a': a, 'b': b, 'rows': rows}


def _resolve_range(range_name=None, start=None, end=None):
    """A preset ('1D', '5D', '1M', ... 'YTD') or custom dates -> (start, end, label)."""
    days = _trading_days()
    if start or end:
        start = _date(start, 'start') if start else days[0]
        end = _date(end, 'end') if end else days[-1]
        if start > end:
            raise ValueError('The start date must be on or before the end date.')
        if end < days[0] or start > days[-1]:
            raise ValueError(f'Prices are available from {days[0]} to {days[-1]}.')
        start, end = max(start, days[0]), min(end, days[-1])
        if not any(start <= d <= end for d in days):
            raise ValueError('There are no trading days in that range (weekends have no trading).')
        return start, end, 'CUSTOM'

    name = (range_name or '1D').upper()
    if name == 'YTD':
        start = max(f'{days[-1][:4]}-01-01', days[0])
    elif name in RANGE_DAYS:
        start = days[-min(RANGE_DAYS[name], len(days))]
    else:
        raise ValueError(f'range must be one of: {", ".join(RANGE_DAYS)}, YTD.')
    return start, days[-1], name


def _pick_interval(start, end):
    """Choose the bar size so a chart has a few hundred points at most."""
    n = sum(1 for d in _trading_days() if start <= d <= end)
    if start >= _intraday_days()[0]:
        if n <= 1:
            return '1m'
        if n <= 5:
            return '5m'
        return '30m'
    return '1d'


def _rows(symbol, start, end, interval):
    """Candles for one symbol between two dates (inclusive), at the given bar size."""
    if symbol == INDEX_SYMBOL:
        return _index_rows(start, end, interval)
    if interval == '1d':
        return [dict(c) for c in _daily_with_today(symbol) if start <= c['t'] <= end]
    rows = [c for c in STATE['intraday'][symbol] if start <= c['t'][:10] <= end]
    minutes = int(interval[:-1])
    if minutes == 1:
        return [dict(c) for c in rows]
    return md.resample(rows, lambda t: md.bucket_label(t, minutes))


def _index_rows(start, end, interval):
    times, aligned = analytics.align({s: _rows(s, start, end, interval) for s in SYMBOLS})
    rows = []
    for i, t in enumerate(times):
        row = {'t': t, 'v': 0}
        for f in 'ohlc':
            row[f] = round(1000 * sum(aligned[s][i][f] / STATE['index_base'][s] for s in SYMBOLS) / len(SYMBOLS), 2)
        rows.append(row)
    return rows


def _price_at(symbol, moment):
    """Price at a moment: minute data where we have it, otherwise that day's closing price."""
    if symbol == INDEX_SYMBOL:
        parts = [_price_at(s, moment) for s in SYMBOLS]
        value = 1000 * sum(p / STATE['index_base'][s] for s, (p, _) in zip(SYMBOLS, parts)) / len(SYMBOLS)
        return round(value, 2), parts[0][1]

    day = moment[:10]
    include_day = True
    if day in _intraday_days():
        candles = [c for c in STATE['intraday'][symbol] if c['t'][:10] == day and c['t'] <= moment]
        if candles:
            return candles[-1]['c'], candles[-1]['t']
        include_day = False         # before that day's opening bell: use the previous close
    for c in reversed(_daily_with_today(symbol)):
        if c['t'] < day or (include_day and c['t'] == day):
            return c['c'], f'{c["t"]} close'
    raise ValueError(f'No prices on or before {day}. History starts on {STATE["daily"][symbol][0]["t"]}.')


# ===========================================================================
# Control Room (admin)
# ===========================================================================

def set_clock(speed=None, paused=None):
    with LOCK:
        changes = []
        if speed not in (None, ''):
            try:
                speed = int(float(speed))
            except (TypeError, ValueError):
                raise ValueError('speed must be a number.') from None
            if not 1 <= speed <= MAX_SPEED:
                raise ValueError(f'speed must be between 1 and {MAX_SPEED}.')
            STATE['speed'] = speed
            changes.append(f'speed set to {speed}x')
        if paused is not None:
            if isinstance(paused, str):
                paused = paused.strip().lower() in ('1', 'true', 'yes')
            STATE['paused'] = bool(paused)
            changes.append('trading paused' if paused else 'trading resumed')
        if changes:
            _log('ADMIN', 'Exchange clock: ' + ', '.join(changes) + '.')
        return {'speed': STATE['speed'], 'paused': STATE['paused'], 'session': STATE['session']}


def trigger_event(kind, symbol=None, pct=None):
    with LOCK:
        if STATE['session'] != 'OPEN' or STATE['paused']:
            raise ValueError('Market events can only be triggered while the market is open and running.')
        kind = str(kind or '').lower()
        try:
            size = float(pct) if pct not in (None, '') else None
        except (TypeError, ValueError):
            raise ValueError('pct must be a number.') from None

        if kind in ('crash', 'rally'):
            size = abs(size) if size else (5.0 if kind == 'crash' else 3.0)
            if size > 9:
                raise ValueError('Keep market-wide moves at 9% or less.')
            sign = -1 if kind == 'crash' else 1
            for s in SYMBOLS:
                _shock(s, sign * size * STATE['rng'].uniform(0.6, 1.4))   # every stock reacts a little differently
            word = 'sell-off' if kind == 'crash' else 'rally'
            headline = f'Market-wide {word}: stocks move about {sign * size:+.1f}% (triggered from the Control Room)'
            _news(None, headline, sign * size)
        elif kind == 'shock':
            symbol = _symbol(symbol)
            if not size or abs(size) > 9:
                raise ValueError('pct must be between -9 and 9, and not 0.')
            _shock(symbol, size)
            headline = f'{symbol} moves {size:+.1f}% in seconds (triggered from the Control Room)'
            _news(symbol, headline, size)
        else:
            raise ValueError('kind must be crash, rally or shock.')
        _log('ADMIN', headline)
        return {'ok': True, 'headline': headline}


def reset_exchange():
    with LOCK:
        reset(speed=STATE.get('speed'))
        return {'ok': True}


def system_status():
    with LOCK:
        return {
            'clock': STATE['clock'].isoformat(timespec='seconds'),
            'session': 'PAUSED' if STATE['paused'] else STATE['session'],
            'speed': STATE['speed'],
            'uptime_seconds': int(real_time.time() - STATE['started_at']),
            'stats': {**STATE['stats'], 'traded_value': round(STATE['stats']['traded_value'], 2)},
            'accounts': len(STATE['accounts']),
            'open_orders': sum(1 for o in STATE['orders'].values() if o['status'] in OPEN_STATUSES),
            'pending_stops': len(STATE['stops']),
            'book_entries': sum(len(b['bids']) + len(b['asks']) for b in STATE['books'].values()),
            'candles_in_memory': sum(len(v) for v in STATE['intraday'].values())
                                 + sum(len(v) for v in STATE['daily'].values()),
            'audit': list(STATE['audit'])[:200],
        }


# ===========================================================================
# Small helpers
# ===========================================================================

def _now():
    return STATE['clock'].strftime('%Y-%m-%d %H:%M:%S')


def _next_seq():
    STATE['seq'] += 1
    return STATE['seq']


def _next_id(prefix):
    STATE['counters'][prefix] = STATE['counters'].get(prefix, 0) + 1
    return f'{prefix}-{STATE["counters"][prefix]:06d}'


def _log(kind, message, account_id=None):
    STATE['audit'].appendleft({'id': _next_seq(), 'time': _now(), 'kind': kind,
                               'account_id': account_id, 'message': message})


def _news(symbol, headline, impact_pct=None):
    STATE['news'].appendleft({'id': _next_seq(), 'time': _now(), 'symbol': symbol, 'headline': headline,
                              'impact_pct': None if impact_pct is None else round(impact_pct, 2)})


def _prices():
    return {s: STATE['stocks'][s]['last'] for s in SYMBOLS}


def _name(symbol):
    return INDEX_NAME if symbol == INDEX_SYMBOL else BY_SYMBOL[symbol]['name']


def _quote(symbol):
    company = BY_SYMBOL[symbol]
    st = STATE['stocks'][symbol]
    book = STATE['books'][symbol]
    change = st['last'] - st['prev_close']
    return {
        'symbol': symbol, 'name': company['name'], 'exchange': company['exchange'], 'sector': company['sector'],
        'price': st['last'],
        'change': round(change, 2),
        'change_pct': round(change / st['prev_close'] * 100, 2),
        'open': st['open'], 'high': st['high'], 'low': st['low'], 'prev_close': st['prev_close'],
        'volume': st['volume'],
        'bid': ob.best_price(book, 'BUY'),
        'ask': ob.best_price(book, 'SELL'),
        'market_cap': round(st['last'] * company['shares']),
    }


def _index_value(field):
    return 1000 * sum(STATE['stocks'][s][field] / STATE['index_base'][s] for s in SYMBOLS) / len(SYMBOLS)


def _index_quote():
    value, prev = _index_value('last'), _index_value('prev_close')
    return {'symbol': INDEX_SYMBOL, 'name': INDEX_NAME, 'value': round(value, 2),
            'change': round(value - prev, 2), 'change_pct': round((value / prev - 1) * 100, 2)}


def _today_candles(symbol):
    candles = STATE['intraday'][symbol]
    today = STATE['clock'].date().isoformat()
    i = len(candles)
    while i > 0 and candles[i - 1]['t'].startswith(today):
        i -= 1
    return candles[i:]


def _sparkline(symbol, points=40):
    closes = [c['c'] for c in _today_candles(symbol)]
    step = max(1, math.ceil(len(closes) / points))
    sampled = closes[::step]
    if closes and (len(closes) - 1) % step:
        sampled.append(closes[-1])
    return sampled


def _sample(rows, limit):
    step = max(1, math.ceil(len(rows) / limit))
    sampled = rows[::step]
    if rows and (len(rows) - 1) % step:
        sampled.append(rows[-1])
    return [dict(r) for r in sampled]


def _trading_days():
    """Every trading day we have prices for, including today."""
    days = [c['t'] for c in STATE['daily'][SYMBOLS[0]]]
    today = STATE['clock'].date().isoformat()
    if not days or days[-1] != today:
        days.append(today)
    return days


def _intraday_days():
    """The days that have 1-minute candles."""
    first = STATE['intraday'][SYMBOLS[0]][0]['t'][:10]
    return [d for d in _trading_days() if d >= first]


def _daily_with_today(symbol):
    rows = STATE['daily'][symbol]
    today = STATE['clock'].date().isoformat()
    if rows and rows[-1]['t'] == today:
        return rows
    st = STATE['stocks'][symbol]
    return rows + [{'t': today, 'o': st['open'], 'h': st['high'], 'l': st['low'], 'c': st['last'], 'v': st['volume']}]


def _symbol(value, allow_index=False):
    symbol = str(value or '').strip().upper()
    if symbol in BY_SYMBOL or (allow_index and symbol == INDEX_SYMBOL):
        return symbol
    raise NotFound(f'Unknown symbol "{symbol}".')


def _symbol_list(value, limit):
    parts = value.split(',') if isinstance(value, str) else list(value or [])
    symbols = []
    for part in parts:
        if str(part).strip():
            symbol = _symbol(part, allow_index=True)
            if symbol not in symbols:
                symbols.append(symbol)
    if not symbols:
        raise ValueError('Choose at least one symbol.')
    if len(symbols) > limit:
        raise ValueError(f'Choose at most {limit} symbols.')
    return symbols


def _get_account(account_id):
    account = STATE['accounts'].get(str(account_id or ''))
    if account is None:
        raise NotFound(f'Account "{account_id}" was not found. It may have been removed by an exchange reset.')
    return account


def _get_order(order_id, account_id):
    order = STATE['orders'].get(str(order_id or ''))
    if order is None or order['account_id'] != account_id:
        raise NotFound(f'Order "{order_id}" was not found for account "{account_id}".')
    return order


def _number(value, name):
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f'{name} must be a number.') from None
    if not math.isfinite(number):
        raise ValueError(f'{name} must be a number.')
    return int(number) if number == int(number) else number


def _price(value):
    if value in (None, ''):
        return None
    return round(_number(value, 'price'), 2)


def _date(value, name):
    try:
        return datetime.strptime(str(value).strip()[:10], '%Y-%m-%d').date().isoformat()
    except ValueError:
        raise ValueError(f'{name} must be a date like 2026-12-17.') from None


def _moment(value, label):
    text = str(value or '').strip().replace('T', ' ')[:16]
    try:
        datetime.strptime(text, '%Y-%m-%d %H:%M')
    except ValueError:
        raise ValueError(f'{label} must look like 2026-12-17 10:30.') from None
    now = md.minute_label(STATE['clock'])
    if text > now:
        raise ValueError(f'{label} ({text}) is in the future: the exchange clock is at {now}.')
    return text
