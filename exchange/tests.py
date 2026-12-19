"""
Tests for the simulated exchange. Run with:   python manage.py test exchange

Each test starts from the same seeded market (seed=7, Thursday 17 Dec 2026, 10:30),
and the background ticker is switched off, so tests move time by calling tick().
"""
import random
from datetime import date

from django.test import SimpleTestCase, override_settings

from . import accounts, analytics, engine, risk
from . import market_data as md
from . import order_book as ob

TODAY = date(2026, 12, 17)


def buy(symbol, qty, kind='MARKET', account='ACC-1000', **extra):
    return engine.place_order({'account_id': account, 'symbol': symbol, 'side': 'BUY', 'type': kind, 'qty': qty, **extra})


def sell(symbol, qty, kind='MARKET', account='ACC-1000', **extra):
    return engine.place_order({'account_id': account, 'symbol': symbol, 'side': 'SELL', 'type': kind, 'qty': qty, **extra})


def last(symbol):
    return engine.STATE['stocks'][symbol]['last']


def move_to(symbol, price):
    """Force a stock to a price (as a news shock would) and run the matching engine."""
    engine._shock(symbol, (price / engine.STATE['stocks'][symbol]['price'] - 1) * 100)


@override_settings(MARKET_AUTOTICK=False)
class ExchangeTestCase(SimpleTestCase):
    def setUp(self):
        engine.reset(seed=7, speed=10, today=TODAY, demo=False)


class OrderBookTests(SimpleTestCase):
    def test_price_time_priority_and_resting_price(self):
        book = ob.new_book()
        ob.add(book, ob.entry('S1', 'A', 'SELL', 10.05, 100, seq=1))
        ob.add(book, ob.entry('S2', 'B', 'SELL', 10.00, 50, seq=2))
        ob.add(book, ob.entry('S3', 'C', 'SELL', 10.00, 50, seq=3))
        ob.add(book, ob.entry('B1', 'D', 'BUY', 10.05, 120, seq=4))
        fills = ob.match(book)
        # Best price first (10.00), and at the same price the oldest order first (S2 before S3).
        self.assertEqual([(f['sell_order'], f['qty'], f['price']) for f in fills],
                         [('S2', 50, 10.00), ('S3', 50, 10.00), ('S1', 20, 10.05)])
        self.assertEqual(book['asks'][0]['qty'], 80)
        self.assertEqual(book['bids'], [])

    def test_market_maker_quotes_both_sides_without_crossing(self):
        book = ob.new_book()
        ob.refresh_market_maker(book, 178.0, random.Random(1), seq=1)
        self.assertEqual(len(book['bids']), ob.MM_LEVELS)
        self.assertLess(book['bids'][0]['price'], 178.0)
        self.assertGreater(book['asks'][0]['price'], 178.0)
        self.assertEqual(ob.match(book), [])


class MarketDataTests(ExchangeTestCase):
    def test_history_covers_a_year_and_ends_at_the_reference_price(self):
        daily = engine.STATE['daily']['GOOGL']
        self.assertEqual(len(daily) + 1, md.HISTORY_DAYS)          # + today's live candle
        self.assertEqual(last('GOOGL'), 178.00)
        days = engine.market_snapshot()['intraday_days']
        self.assertEqual(len(days), md.INTRADAY_DAYS)
        self.assertEqual(days[-1], '2026-12-17')
        for c in daily + engine.STATE['intraday']['GOOGL']:
            self.assertGreaterEqual(c['h'], max(c['o'], c['c']))
            self.assertLessEqual(c['l'], min(c['o'], c['c']))

    def test_ticks_move_the_clock_and_build_candles(self):
        before = len(engine.STATE['intraday']['AMZN'])
        for _ in range(12):
            engine.tick(1.0)                                     # 12 x 10 simulated seconds = 2 minutes
        self.assertEqual(engine.STATE['clock'].strftime('%H:%M'), '10:32')
        self.assertEqual(len(engine.STATE['intraday']['AMZN']), before + 2)

    def test_session_closes_expires_day_orders_and_reopens_next_day(self):
        buy('AAPL', 5, 'LIMIT', limit_price=round(last('AAPL') * 0.95, 2), tif='DAY')
        gtc = buy('MSFT', 1, 'LIMIT', limit_price=round(last('MSFT') * 0.95, 2), tif='GTC')
        engine.set_clock(speed=600)
        while engine.STATE['session'] == 'OPEN':
            engine.tick(1.0)
        self.assertEqual(engine.STATE['clock'].strftime('%H:%M'), '16:00')
        statuses = {o['tif']: o['status'] for o in engine.list_orders('ACC-1000')}
        self.assertEqual(statuses['DAY'], 'EXPIRED')
        self.assertEqual(statuses['GTC'], 'OPEN')
        for _ in range(engine.CLOSED_PAUSE_TICKS):
            engine.tick(1.0)
        self.assertEqual(engine.STATE['session'], 'OPEN')
        self.assertEqual(engine.STATE['clock'].strftime('%Y-%m-%d %H:%M'), '2026-12-18 09:30')
        self.assertEqual(engine.STATE['daily']['MSFT'][-1]['t'], '2026-12-17')
        self.assertEqual(engine.get_order(gtc['id'], 'ACC-1000')['status'], 'OPEN')


class OrderFlowTests(ExchangeTestCase):
    def test_market_buy_fills_and_settles(self):
        order = buy('GOOGL', 10)
        self.assertEqual(order['status'], 'FILLED')
        self.assertEqual(order['filled_qty'], 10)
        acc = engine.account_detail('ACC-1000')
        self.assertEqual(acc['holdings'][0]['qty'], 10)
        expected_cash = accounts.STARTING_CASH - order['filled_value'] - order['fees']
        self.assertAlmostEqual(acc['cash'], expected_cash, places=2)
        self.assertGreaterEqual(order['fees'], accounts.MIN_FEE)

    def test_limit_buy_rests_then_fills_when_price_falls(self):
        target = round(last('INFY') * 0.98, 2)
        order = buy('INFY', 100, 'LIMIT', limit_price=target)
        self.assertEqual(order['status'], 'OPEN')
        move_to('INFY', target * 0.99)
        filled = engine.get_order(order['id'], 'ACC-1000')
        self.assertEqual(filled['status'], 'FILLED')
        self.assertEqual(filled['avg_fill_price'], target)       # resting order trades at its own price

    def test_stop_loss_triggers_on_a_fall(self):
        buy('AMZN', 20)
        stop = round(last('AMZN') * 0.97, 2)
        order = sell('AMZN', 20, 'STOP', stop_price=stop)
        self.assertEqual(order['status'], 'TRIGGER_PENDING')
        move_to('AMZN', stop * 0.995)
        done = engine.get_order(order['id'], 'ACC-1000')
        self.assertEqual(done['status'], 'FILLED')
        self.assertIsNotNone(done['triggered_at'])
        self.assertEqual(engine.account_detail('ACC-1000')['holdings'], [])

    def test_cancel_and_modify(self):
        order = buy('META', 5, 'LIMIT', limit_price=round(last('META') * 0.95, 2))
        changed = engine.modify_order(order['id'], 'ACC-1000', {'qty': 8, 'limit_price': round(last('META') * 0.96, 2)})
        self.assertEqual(changed['qty'], 8)
        self.assertEqual(changed['status'], 'OPEN')
        cancelled = engine.cancel_order(order['id'], 'ACC-1000')
        self.assertEqual(cancelled['status'], 'CANCELLED')
        with self.assertRaises(ValueError):
            engine.cancel_order(order['id'], 'ACC-1000')

    def test_open_buy_orders_reserve_buying_power(self):
        price = round(last('MSFT') * 0.99, 2)
        buy('MSFT', 200, 'LIMIT', limit_price=price)              # about $83k held back
        second = buy('MSFT', 100, 'LIMIT', limit_price=price)
        self.assertEqual(second['status'], 'REJECTED')
        self.assertEqual(second['reject_code'], 'INSUFFICIENT_FUNDS')

    def test_pnl_adds_up(self):
        buy('NVDA', 300)
        move_to('NVDA', last('NVDA') * 1.05)
        sell('NVDA', 100)
        acc = engine.account_detail('ACC-1000')
        self.assertAlmostEqual(acc['total_pnl'], acc['realized_pnl'] + acc['unrealized_pnl'] - acc['fees_paid'], delta=0.05)
        self.assertGreater(acc['realized_pnl'], 0)


class RiskTests(ExchangeTestCase):
    def test_rejections(self):
        cases = [
            (lambda: buy('GOOGL', 100_000), 'MAX_QUANTITY'),
            (lambda: buy('GOOGL', 0), 'BAD_QUANTITY'),
            (lambda: buy('MSFT', 700), 'MAX_VALUE'),           # 700 x $420 > $250k
            (lambda: buy('META', 200), 'INSUFFICIENT_FUNDS'),
            (lambda: sell('GOOGL', 1), 'INSUFFICIENT_SHARES'),
            (lambda: buy('GOOGL', 1, 'LIMIT', limit_price=last('GOOGL') * 1.5), 'PRICE_BAND'),
            (lambda: sell('GOOGL', 1, 'STOP', stop_price=last('GOOGL') * 1.01), 'STOP_SIDE'),
        ]
        for place, code in cases:
            with self.subTest(code=code):
                order = place()
                self.assertEqual(order['status'], 'REJECTED')
                self.assertEqual(order['reject_code'], code)

    def test_market_closed(self):
        engine.set_clock(paused=True)
        self.assertEqual(buy('GOOGL', 1)['reject_code'], 'MARKET_CLOSED')

    def test_self_trade_prevention(self):
        buy('ORCL', 50)
        sell('ORCL', 50, 'LIMIT', limit_price=round(last('ORCL') * 1.03, 2))
        order = buy('ORCL', 10, 'LIMIT', limit_price=round(last('ORCL') * 1.04, 2))
        self.assertEqual(order['reject_code'], 'SELF_TRADE')

    def test_cash_needed_includes_buffer_for_market_orders(self):
        market = {'type': 'MARKET', 'side': 'BUY'}
        limit = {'type': 'LIMIT', 'side': 'BUY', 'limit_price': 100}
        self.assertGreater(risk.cash_needed(market, 10, 100), risk.cash_needed(limit, 10, 100))


class AnalyticsTests(ExchangeTestCase):
    def test_compare_aligns_series_and_builds_correlation(self):
        data = engine.compare('GOOGL,AMZN,INFY,SIM12', '1M')
        self.assertEqual(data['interval'], '30m')
        for s in data['series']:
            self.assertEqual(len(s['pct']), len(data['times']))
        matrix = data['correlation']['matrix']
        self.assertEqual([matrix[i][i] for i in range(4)], [1.0] * 4)
        self.assertEqual(matrix[0][1], matrix[1][0])

    def test_range_presets_pick_sensible_bar_sizes(self):
        expected = {'1D': '1m', '5D': '5m', '1M': '30m', '6M': '1d', '1Y': '1d'}
        for name, interval in expected.items():
            self.assertEqual(engine.stock_candles('AAPL', name)['interval'], interval)
        custom = engine.stock_candles('AAPL', start='2026-06-01', end='2026-06-30')
        self.assertEqual((custom['interval'], custom['candles'][0]['t']), ('1d', '2026-06-01'))

    def test_day_overlay_and_snapshot(self):
        days = engine.market_snapshot()['intraday_days']
        overlay = engine.day_overlay('GOOGL,AMZN', ','.join(days[-3:]), 15)
        self.assertEqual(len(overlay['lines']), 6)
        self.assertEqual(overlay['times'][0], '09:30')
        self.assertEqual(overlay['lines'][0]['pct'][-1] is not None, True)     # a full past day
        snap = engine.snapshot_compare('GOOGL,SIM12', f'{days[-2]} 12:00', '2026-12-17 10:30')
        self.assertEqual(snap['rows'][0]['price_b'], last('GOOGL'))
        with self.assertRaises(ValueError):
            engine.snapshot_compare('GOOGL', '2026-12-17 10:00', '2026-12-17 15:00')   # the future

    def test_maths(self):
        self.assertEqual(analytics.max_drawdown([100, 120, 90, 130]), 0.25)
        self.assertAlmostEqual(analytics.correlation([1, 2, 3, 4], [2, 4, 6, 8]), 1.0)
        self.assertEqual(analytics.pct_change([110, 90], 100), [10.0, -10.0])


@override_settings(MARKET_AUTOTICK=False)
class ApiTests(SimpleTestCase):
    def setUp(self):
        engine.reset(seed=7, speed=10, today=TODAY, demo=True)

    def test_market_endpoint(self):
        data = self.client.get('/api/market/').json()
        self.assertEqual(len(data['quotes']), 12)
        self.assertEqual(data['session'], 'OPEN')

    def test_account_order_round_trip(self):
        res = self.client.post('/api/accounts/', {'name': 'Asha'}, content_type='application/json')
        self.assertEqual(res.status_code, 201)
        account_id = res.json()['id']

        res = self.client.post('/api/orders/', {'account_id': account_id, 'symbol': 'INFY', 'side': 'BUY',
                                                'type': 'MARKET', 'qty': 100}, content_type='application/json')
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.json()['status'], 'FILLED')

        res = self.client.post('/api/orders/', {'account_id': account_id, 'symbol': 'INFY', 'side': 'SELL',
                                                'type': 'MARKET', 'qty': 500}, content_type='application/json')
        self.assertEqual(res.status_code, 422)
        self.assertEqual(res.json()['reject_code'], 'INSUFFICIENT_SHARES')

        holdings = self.client.get(f'/api/accounts/{account_id}/').json()['holdings']
        self.assertEqual(holdings[0]['qty'], 100)
        self.assertEqual(len(self.client.get(f'/api/accounts/{account_id}/trades/').json()), 1)

    def test_errors_are_json(self):
        self.assertEqual(self.client.get('/api/stocks/NOPE/').status_code, 404)
        self.assertEqual(self.client.get('/api/accounts/ACC-9999/').status_code, 404)
        self.assertEqual(self.client.get('/api/compare/?symbols=GOOGL&range=10Y').status_code, 400)
        self.assertEqual(self.client.post('/api/orders/', 'not json', content_type='application/json').status_code, 400)
        self.assertEqual(self.client.delete('/api/market/').status_code, 405)

    def test_control_room(self):
        self.assertEqual(self.client.post('/api/admin/clock/', {'speed': 60}, content_type='application/json').json()['speed'], 60)
        before = engine.market_snapshot()['index']['value']
        self.client.post('/api/admin/event/', {'kind': 'crash', 'pct': 5}, content_type='application/json')
        self.assertLess(engine.market_snapshot()['index']['value'], before)
        self.assertIn('audit', self.client.get('/api/admin/system/').json())
