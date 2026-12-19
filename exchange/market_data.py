"""
Simulated market data: where every price in the app comes from.

Prices follow a random walk (geometric Brownian motion, the textbook stock-price
model): at each step the price changes by a small random percentage.

Stocks don't move independently. Each random shock is a mix of
    a market-wide shock  (every stock feels it),
    a sector shock       (e.g. all IT-services stocks feel it), and
    the company's own shock.
That is why the correlation matrix on the Compare page shows real structure:
Infosys moves more like Accenture than like Tesla.

Candles ("OHLCV") are dicts:
    {"t": "2026-12-17 10:31", "o": open, "h": high, "l": low, "c": close, "v": volume}
Daily candles use just the date as "t": "2026-12-17".
"""
import math
from datetime import datetime, time, timedelta

from .companies import COMPANIES, SECTORS

OPEN_TIME = time(9, 30)
CLOSE_TIME = time(16, 0)
MINUTES_PER_SESSION = 390                 # 09:30 -> 16:00
TRADING_DAYS_PER_YEAR = 252
SECONDS_PER_TRADING_YEAR = TRADING_DAYS_PER_YEAR * MINUTES_PER_SESSION * 60

HISTORY_DAYS = 252      # one year of daily candles
INTRADAY_DAYS = 22      # about one month of 1-minute candles

MARKET_WEIGHT = 0.6     # share of each shock that comes from the whole market
SECTOR_WEIGHT = 0.45    # ... from the company's sector
OWN_WEIGHT = math.sqrt(1 - MARKET_WEIGHT ** 2 - SECTOR_WEIGHT ** 2)   # ... from the company itself
OVERNIGHT_GAP = 0.25    # size of the overnight jump, as a fraction of one day's volatility


# ---------------------------------------------------------------------------
# Trading calendar (weekdays only - public holidays are ignored in this simulation)
# ---------------------------------------------------------------------------

def is_trading_day(day):
    return day.weekday() < 5


def latest_trading_day(day):
    while not is_trading_day(day):
        day -= timedelta(days=1)
    return day


def next_trading_day(day):
    day += timedelta(days=1)
    while not is_trading_day(day):
        day += timedelta(days=1)
    return day


def previous_trading_days(last_day, count):
    """The `count` trading days ending with `last_day`, oldest first."""
    days = []
    day = last_day
    while len(days) < count:
        if is_trading_day(day):
            days.append(day)
        day -= timedelta(days=1)
    return days[::-1]


def session_open(day):
    return datetime.combine(day, OPEN_TIME)


def session_close(day):
    return datetime.combine(day, CLOSE_TIME)


def minute_label(moment):
    return moment.strftime('%Y-%m-%d %H:%M')


def session_times(interval_minutes):
    """['09:30', '09:35', ...] - the x-axis for intraday charts."""
    start = 9 * 60 + 30
    return [f'{m // 60:02d}:{m % 60:02d}' for m in range(start, start + MINUTES_PER_SESSION, interval_minutes)]


# ---------------------------------------------------------------------------
# Random price moves
# ---------------------------------------------------------------------------

def random_shocks(rng):
    """One correlated random number per company (mean 0, standard deviation 1)."""
    market = rng.gauss(0, 1)
    sector = {name: rng.gauss(0, 1) for name in SECTORS}
    return {
        c['symbol']: MARKET_WEIGHT * market + SECTOR_WEIGHT * sector[c['sector']] + OWN_WEIGHT * rng.gauss(0, 1)
        for c in COMPANIES
    }


def move_price(price, company, seconds, shock):
    """Geometric Brownian motion: the price after `seconds` of trading."""
    years = seconds / SECONDS_PER_TRADING_YEAR
    sigma, mu = company['volatility'], company['drift']
    return price * math.exp((mu - sigma ** 2 / 2) * years + sigma * math.sqrt(years) * shock)


def overnight_gap(price, company, rng):
    """Stocks rarely open exactly where they closed: apply a small random jump."""
    daily_sigma = company['volatility'] / math.sqrt(TRADING_DAYS_PER_YEAR)
    return price * math.exp(rng.gauss(0, daily_sigma * OVERNIGHT_GAP))


def traded_volume(company, seconds, minute_of_session, rng):
    """Shares traded in `seconds`. Volume is U-shaped: busiest near the open and the close."""
    x = minute_of_session / MINUTES_PER_SESSION
    busy = (0.5 + 3 * (x - 0.5) ** 2) / 0.75          # averages 1.0 over the day
    per_second = company['avg_volume'] / (MINUTES_PER_SESSION * 60)
    return int(per_second * seconds * busy * rng.lognormvariate(-0.125, 0.5))


# ---------------------------------------------------------------------------
# Candles
# ---------------------------------------------------------------------------

def add_to_candles(candles, label, price, volume):
    """Record a trade in the candle for `label`, starting a new candle when the minute changes."""
    price = round(price, 2)
    if candles and candles[-1]['t'] == label:
        c = candles[-1]
        c['h'] = max(c['h'], price)
        c['l'] = min(c['l'], price)
        c['c'] = price
        c['v'] += volume
    else:
        candles.append({'t': label, 'o': price, 'h': price, 'l': price, 'c': price, 'v': volume})


def bucket_label(label, minutes):
    """'2026-12-17 10:47' with minutes=15 -> '2026-12-17 10:45'. Buckets start at the 09:30 open."""
    day, hm = label.split(' ')
    h, m = hm.split(':')
    since_open = int(h) * 60 + int(m) - (9 * 60 + 30)
    start = 9 * 60 + 30 + since_open - since_open % minutes
    return f'{day} {start // 60:02d}:{start % 60:02d}'


def resample(candles, key):
    """Merge consecutive candles that share the same key (same day, same 5-minute bucket...)."""
    out = []
    for c in candles:
        k = key(c['t'])
        if out and out[-1]['t'] == k:
            last = out[-1]
            last['h'] = max(last['h'], c['h'])
            last['l'] = min(last['l'], c['l'])
            last['c'] = c['c']
            last['v'] += c['v']
        else:
            out.append({'t': k, 'o': c['o'], 'h': c['h'], 'l': c['l'], 'c': c['c'], 'v': c['v']})
    return out


# ---------------------------------------------------------------------------
# History: one year of prices, generated when the server starts
# ---------------------------------------------------------------------------

def generate_history(rng, today, minutes_today):
    """
    Build HISTORY_DAYS of daily candles and INTRADAY_DAYS of 1-minute candles for every
    company, ending `minutes_today` minutes after today's opening bell.

    Returns (daily, intraday): dicts of symbol -> list of candles, oldest first.
    `daily` holds completed days only; today's candle is still being built.
    """
    days = previous_trading_days(today, HISTORY_DAYS)
    old_days, recent_days = days[:-INTRADAY_DAYS], days[-INTRADAY_DAYS:]

    price = {c['symbol']: c['price'] for c in COMPANIES}    # any start works: we rescale at the end
    daily = {c['symbol']: [] for c in COMPANIES}
    intraday = {c['symbol']: [] for c in COMPANIES}

    # 1) Older days: one random move per day.
    for day in old_days:
        shocks = random_shocks(rng)
        for c in COMPANIES:
            s = c['symbol']
            o = overnight_gap(price[s], c, rng)
            cl = move_price(o, c, MINUTES_PER_SESSION * 60, shocks[s])
            wiggle = c['volatility'] / math.sqrt(TRADING_DAYS_PER_YEAR) / 2
            daily[s].append({
                't': day.isoformat(), 'o': o, 'c': cl,
                'h': max(o, cl) * (1 + abs(rng.gauss(0, wiggle))),
                'l': min(o, cl) * (1 - abs(rng.gauss(0, wiggle))),
                'v': int(c['avg_volume'] * rng.lognormvariate(-0.08, 0.4)),
            })
            price[s] = cl

    # 2) Recent days: minute by minute (needed for intraday charts and "Day vs Day").
    for day in recent_days:
        minutes = minutes_today if day == today else MINUTES_PER_SESSION
        start = session_open(day)
        first_index = {}
        for c in COMPANIES:
            price[c['symbol']] = overnight_gap(price[c['symbol']], c, rng)
            first_index[c['symbol']] = len(intraday[c['symbol']])
        for i in range(minutes):
            label = minute_label(start + timedelta(minutes=i))
            shocks = random_shocks(rng)
            for c in COMPANIES:
                s = c['symbol']
                o = price[s]
                cl = move_price(o, c, 60, shocks[s])
                wiggle = c['volatility'] / math.sqrt(SECONDS_PER_TRADING_YEAR / 60) / 2
                intraday[s].append({
                    't': label, 'o': o, 'c': cl,
                    'h': max(o, cl) * (1 + abs(rng.gauss(0, wiggle))),
                    'l': min(o, cl) * (1 - abs(rng.gauss(0, wiggle))),
                    'v': traded_volume(c, 60, i, rng),
                })
                price[s] = cl
        if day != today:
            for c in COMPANIES:
                s = c['symbol']
                daily[s].extend(resample(intraday[s][first_index[s]:], lambda t: t[:10]))

    # 3) Rescale each company so that "now" is exactly its reference price.
    for c in COMPANIES:
        s = c['symbol']
        k = c['price'] / price[s]
        for candle in daily[s] + intraday[s]:
            for field in 'ohlc':
                candle[field] = round(candle[field] * k, 2)

    return daily, intraday
