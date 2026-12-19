"""
The HTTP API. Each view is a thin wrapper: read the request, call the engine, return JSON.

The @api decorator does the shared work for every endpoint:
  - starts the simulated market on the first request,
  - allows only the listed HTTP methods,
  - holds the engine LOCK while the view runs and the JSON is built, so the
    background ticker can't change prices halfway through a response,
  - turns engine errors into JSON: NotFound -> 404, ValueError -> 400.
"""
import json
from functools import wraps

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from . import engine


def api(*methods):
    def decorate(view):
        @csrf_exempt
        @require_http_methods(methods)
        @wraps(view)
        def wrapper(request, *args, **kwargs):
            engine.ensure_started()
            try:
                with engine.LOCK:
                    result = view(request, *args, **kwargs)
                    status = 200
                    if isinstance(result, tuple):
                        result, status = result
                    return JsonResponse(result, status=status, safe=False)
            except engine.NotFound as exc:
                return JsonResponse({'error': str(exc)}, status=404)
            except ValueError as exc:
                return JsonResponse({'error': str(exc)}, status=400)
        return wrapper
    return decorate


def read_json(request):
    try:
        data = json.loads(request.body or b'{}')
    except json.JSONDecodeError:
        raise ValueError('The request body must be valid JSON.') from None
    if not isinstance(data, dict):
        raise ValueError('The request body must be a JSON object.')
    return data


# ----- Market data -----------------------------------------------------------

@api('GET')
def market(request):
    """GET /api/market/  -> clock, session, index, quotes for every stock, news"""
    return engine.market_snapshot()


@api('GET')
def stock(request, symbol):
    """GET /api/stocks/GOOGL/  -> quote, company stats, order book depth, time & sales"""
    return engine.stock_detail(symbol)


@api('GET')
def candles(request, symbol):
    """GET /api/stocks/GOOGL/candles/?range=5D   or   ?start=2026-11-02&end=2026-12-17"""
    q = request.GET
    return engine.stock_candles(symbol, q.get('range'), q.get('start'), q.get('end'))


# ----- Comparison ------------------------------------------------------------

@api('GET')
def compare(request):
    """GET /api/compare/?symbols=GOOGL,AMZN,INFY&range=1M   (or start=&end=)"""
    q = request.GET
    return engine.compare(q.get('symbols', ''), q.get('range'), q.get('start'), q.get('end'))


@api('GET')
def compare_days(request):
    """GET /api/compare/days/?symbols=GOOGL&days=2026-12-15,2026-12-16&interval=5"""
    q = request.GET
    return engine.day_overlay(q.get('symbols', ''), q.get('days', ''), q.get('interval', 5))


@api('GET')
def compare_snapshot(request):
    """GET /api/compare/snapshot/?symbols=GOOGL,AMZN&a=2026-12-15 11:00&b=2026-12-17 14:30"""
    q = request.GET
    return engine.snapshot_compare(q.get('symbols', ''), q.get('a'), q.get('b'))


# ----- Orders ----------------------------------------------------------------

@api('GET', 'POST')
def orders(request):
    """GET  /api/orders/?account=ACC-1001&status=open|all
       POST /api/orders/  {account_id, symbol, side, type, qty, limit_price, stop_price, tif}"""
    if request.method == 'POST':
        order = engine.place_order(read_json(request))
        if order['status'] == 'REJECTED':
            return {**order, 'error': order['reason']}, 422     # recorded, but refused by the risk checks
        return order, 201
    return engine.list_orders(request.GET.get('account'), request.GET.get('status', 'all'))


@api('POST')
def order_preview(request):
    """POST /api/orders/preview/  (same body as placing an order) -> cost estimate + risk check"""
    return engine.preview_order(read_json(request))


@api('GET', 'PATCH', 'DELETE')
def order(request, order_id):
    """GET / PATCH (modify) / DELETE (cancel)  /api/orders/ORD-000012/?account=ACC-1001"""
    account_id = request.GET.get('account')
    if request.method == 'DELETE':
        return engine.cancel_order(order_id, account_id)
    if request.method == 'PATCH':
        return engine.modify_order(order_id, account_id, read_json(request))
    return engine.get_order(order_id, account_id)


# ----- Accounts --------------------------------------------------------------

@api('GET', 'POST')
def accounts(request):
    """GET /api/accounts/ -> leaderboard      POST /api/accounts/ {name} -> new account"""
    if request.method == 'POST':
        return engine.create_account(read_json(request).get('name')), 201
    return engine.list_accounts()


@api('GET')
def account(request, account_id):
    """GET /api/accounts/ACC-1001/  -> cash, holdings, P&L, equity history"""
    return engine.account_detail(account_id)


@api('GET')
def account_trades(request, account_id):
    """GET /api/accounts/ACC-1001/trades/  -> executed trades, newest first"""
    return engine.account_trades(account_id)


# ----- Control Room ----------------------------------------------------------

@api('POST')
def admin_clock(request):
    """POST /api/admin/clock/  {speed: 60}  or  {paused: true}"""
    data = read_json(request)
    return engine.set_clock(data.get('speed'), data.get('paused'))


@api('POST')
def admin_event(request):
    """POST /api/admin/event/  {kind: "crash"|"rally"|"shock", symbol?, pct?}"""
    data = read_json(request)
    return engine.trigger_event(data.get('kind'), data.get('symbol'), data.get('pct'))


@api('POST')
def admin_reset(request):
    """POST /api/admin/reset/  -> brand new market (all accounts are removed)"""
    return engine.reset_exchange()


@api('GET')
def admin_system(request):
    """GET /api/admin/system/  -> health counters + audit trail"""
    return engine.system_status()
