# -*- coding: utf-8 -*-
"""Ouinex connector for CCXT, asynchronous flavour (`ccxt.async_support` equivalent).

Same behaviour as the sync class; only the transport differs. Remember to
`await exchange.close()` (or use `async with`) to release the aiohttp session.
"""

import asyncio
import copy
import json
import time

from ccxt.async_support.base.exchange import Exchange
from ccxt.base.errors import BadSymbol, ExchangeError, ExchangeNotAvailable, NetworkError, NotSupported, RequestTimeout

from ccxt_ouinex.base import OuinexBase
from ccxt_ouinex.private_base import LIGHT_PUBLIC_QUERY, PRIVATE_FEATURES, PRIVATE_HAS

def _resolve_ws_connect():
    """the websockets client: the asyncio one (websockets >= 13), else the legacy one (websockets 12).
    The arguments used below (subprotocols, open_timeout, close_timeout) mean the same in both. (None, OSError) when the
    package is absent: websockets is only needed for fetch_order_book."""
    try:
        from websockets.exceptions import WebSocketException
    except ImportError:
        return None, OSError
    try:
        from websockets.asyncio.client import connect
    except ImportError:
        try:
            from websockets.client import connect
        except ImportError:
            return None, OSError
    return connect, WebSocketException


ws_connect, WebSocketException = _resolve_ws_connect()


class ouinex(OuinexBase, Exchange):

    def describe(self):
        # Freqtrade reads the `has` of THIS class at start-up (ccxt.pro, else ccxt.async_support): the private API is
        # declared here and really provided, see the section at the end (a sync twin run in a thread)
        return self.deep_extend(super(ouinex, self).describe(), {'has': PRIVATE_HAS, 'features': PRIVATE_FEATURES})

    # ------------------------------------------------------------------ transport

    async def spot_post_graphql(self, params={}):
        return await self.request('graphql', ['spot', 'post'], 'POST', params)

    async def margin_post_graphql(self, params={}):
        return await self.request('graphql', ['margin', 'post'], 'POST', params)

    async def fetch2(self, *args, **kwargs):
        """central guard: every exception raised from a request leaves with a redacted message, and CCXT's copies (`last_*`, history
        cache entries, whose error is that exception) are masked on the error path too. The arguments go through UNTOUCHED, whatever their
        shape: CCXT changed this signature within the 4.5 line (path, api, method, params, headers, body, config, then path, api, method,
        params, config), and its own request() calls it with the shape of its version: both forms are accepted"""
        try:
            response = await super(ouinex, self).fetch2(*args, **kwargs)
        except Exception as e:
            cut = self.cut_while_reading(e)
            if cut is not None:  # the connection broke while the body was read: a NetworkError (the caller reads the state, never resends)
                self.redact_error(e)
                self.scrub_last()
                self.redact_error(cut)
                raise cut from e
            self.redact_error(e)
            self.scrub_last()
            raise
        if self.fetchHistoryCacheSize > 0:
            self.scrub_last()
        return response

    async def graphql_request(self, api, query, variables=None):
        """single entry point for every GraphQL call: goes through the implicit API, hence the CCXT rate limiter"""
        request = self.graphql_payload(api, query, variables)
        if api == 'spot':
            response = await self.spot_post_graphql(request)
        else:
            response = await self.margin_post_graphql(request)
        return self.graphql_data(response)

    # ------------------------------------------------------------------ time and status

    async def fetch_time(self, params={}):
        """server time in ms from the HTTP Date header of a light public query (second resolution); see the sync class"""
        await self.graphql_request('margin', LIGHT_PUBLIC_QUERY)
        return self.time_from_headers(self.last_response_headers)

    async def fetch_status(self, params={}):
        """CCXT status structure: ok / maintenance (HTTP 5xx) / error; never raises"""
        try:
            await self.graphql_request('margin', LIGHT_PUBLIC_QUERY)
        except Exception as e:
            return self.status_from_error(e)
        return {'status': 'ok', 'updated': self.milliseconds(), 'eta': None, 'url': None, 'info': None}

    # ------------------------------------------------------------------ markets

    async def fetch_markets(self, params={}):
        """retrieves all public markets: spot via instruments, swaps via margin_instruments"""
        spot_query, margin_query = self.markets_queries()
        spot = await self.graphql_request('spot', spot_query)
        margin = await self.graphql_request('margin', margin_query)
        return self.parse_markets_payload(spot, margin)

    async def fetch_currencies(self, params={}):
        """retrieves public currencies (spot currencies, plus margin_currencies)"""
        spot_query, margin_query = self.currencies_queries()
        spot = await self.graphql_request('spot', spot_query)
        margin = await self.graphql_request('margin', margin_query)
        return self.parse_currencies_payload(spot, margin)

    # ------------------------------------------------------------------ tickers

    async def fetch_ticker(self, symbol, params={}):
        """fetches the best bid / ask of a market (no 24h statistics are public)"""
        await self.load_markets()
        market = self.market(symbol)
        tickers = await self.fetch_tickers([market['symbol']], params)
        ticker = self.safe_dict(tickers, market['symbol'])
        if ticker is None:
            raise BadSymbol(self.id + ' fetch_ticker() found no price for ' + symbol)
        return ticker

    async def fetch_quote_to_settle_rate(self, symbol, params={}):
        """float: how many units of the SETTLEMENT currency one unit of the market's QUOTE currency is worth (1.0 when they are
        the same, with no request). Read from the platform's own FX perpetuals: the mid ((bid + ask) / 2) of QUOTE/SETTLE, or
        1 / mid of SETTLE/QUOTE (USD and USDT are one unit). Without bid/ask (FX closed, weekend) the close of the route's last 1h candle,
        if not older than `options.settleRateMaxAgeHours` (72); which one was used: `settle_rate_source(symbol)`. It is an ESTIMATE made before an order: the exact rate of a fill is
        the `cross_quote_price` of that order (order['info']). Cached `options.settleRateTtl` seconds (60) per currency pair.
        NotSupported when no FX market routes the pair, ExchangeNotAvailable when the route has no bid/ask and no recent candle."""
        await self.load_markets()
        key, route, invert = self.settle_rate_plan(self.market(symbol))
        if route is None:
            return 1.0
        rate = self.cached_settle_rate(key)
        if rate is None:
            try:
                ticker = await self.fetch_ticker(route, params)
            except BadSymbol:  # the platform sends no price row for that route: same answer as a row without bid/ask
                ticker = {}
            try:
                rate = self.settle_rate_from_ticker(ticker, route, invert)
                self.store_settle_rate(key, rate)
            except ExchangeNotAvailable:  # no bid/ask (weekend): the close of the route's last 1h candle, if recent enough
                bars = await self.fetch_ohlcv(route, '1h', None, self.settle_rate_candle_limit())
                rate = self.settle_rate_from_candles(key, bars, route, invert)
        return rate

    async def fetch_quote_to_settle_rates(self, symbols=None, params={}):
        """{symbol: rate} for many contract markets with ONE price request (symbols None = every swap): what a start-up needs
        (a market-by-market loop is slowed by the connector's rate limit). Same rates, same cache as `fetch_quote_to_settle_rate`;
        a market whose rate cannot be read is ABSENT from the answer: call the single method for it to get the reason."""
        await self.load_markets()
        by_symbol, routes = self.settle_rates_batch_plan(symbols)
        tickers = await self.fetch_tickers([r[0] for r in routes.values()], params) if routes else {}
        candles = {}
        for key, route in self.settle_rates_missing_prices(routes, tickers).items():  # no bid/ask (weekend): last 1h candle, one request per route
            try:
                candles[key] = await self.fetch_ohlcv(route, '1h', None, self.settle_rate_candle_limit())
            except ExchangeError:
                pass
        return self.settle_rates_from_tickers(by_symbol, routes, tickers, candles)

    async def fetch_tickers(self, symbols=None, params={}):
        """fetches best bid / ask for several markets; no symbols = every market of options.defaultType"""
        await self.load_markets()
        symbols, types = self.tickers_plan(symbols)
        swap_data = await self.graphql_request('margin', self.SWAP_TICKERS_QUERY) if 'swap' in types else None
        spot_data = await self.graphql_request('spot', self.SPOT_TICKERS_QUERY) if 'spot' in types else None
        return self.parse_tickers_payload(swap_data, spot_data, symbols)

    # ------------------------------------------------------------------ OHLCV

    async def fetch_ohlcv(self, symbol, timeframe='1m', since=None, limit=None, params={}):
        """fetches OHLCV bars (public chart datafeed). Bars are stamped with their OPEN time, UTC.
        `limit` bars are returned when they exist: the first `limit` bars from `since` when it is given, otherwise the last `limit` bars up to now
        (the bar being built included). Fewer come back when the market was closed or the history is missing."""
        await self.load_markets()
        market = self.market(symbol)
        api, query, variables, key, limit = self.ohlcv_request(market, timeframe, since, limit)
        data = await self.graphql_request(api, query, variables)
        return self.parse_ohlcv_payload(data, key, market, timeframe, since, limit)

    # ------------------------------------------------------------------ order book

    async def ws_snapshot(self, api, query, variables):
        """one-shot GraphQL subscription (graphql-transport-ws), websockets.asyncio client"""
        if ws_connect is None:
            raise NotSupported(self.id + ' fetch_order_book() needs the websockets package (pip install websockets)')
        timeout = self.safe_integer(self.options, 'wsTimeout', 10000) / 1000
        await self.throttle(1)
        state = {}
        try:
            async with ws_connect(self.ws_url(api), subprotocols=['graphql-transport-ws'], open_timeout=timeout, close_timeout=2) as ws:
                await ws.send(self.json({'type': 'connection_init'}))
                deadline = time.time() + timeout
                while True:
                    remaining = deadline - time.time()
                    if remaining <= 0:
                        raise TimeoutError('deadline')
                    raw = await asyncio.wait_for(ws.recv(), remaining)
                    message = json.loads(raw)
                    to_send, data = self.ws_step(message, state, query, variables, api)
                    for out in to_send:
                        try:
                            await ws.send(out)
                        except Exception:
                            if data is None:
                                raise
                    if data is not None:
                        return data
        except (TimeoutError, asyncio.TimeoutError):  # the two are the same class from Python 3.11
            raise RequestTimeout(self.id + ' order book snapshot timed out after ' + str(timeout) + 's')
        except (OSError, WebSocketException) as e:
            raise NetworkError(self.id + ' websocket error ' + str(e))

    async def fetch_order_book(self, symbol, limit=None, params={}):
        """order book snapshot, emulated with a one-shot websocket subscription (the venue has no query for it)"""
        await self.load_markets()
        market = self.market(symbol)
        api, query, key = self.order_book_request(market)
        data = await self.ws_snapshot(api, query, {'i': market['id']})
        return self.finish_order_book(data, key, market['symbol'], limit)

    # ------------------------------------------------------------------ private API
    # The private logic is written once, in the sync class. The async class gives the same methods by running them in a
    # thread on a sync TWIN built from this instance (same keys, same options, same hosts, same markets). The twin keeps
    # the session token and has its own rate limiter. Freqtrade sends its orders through the sync class: this lets
    # the start-up check pass, and lets asyncio code place an order without blocking its loop.

    # Options that belong to the copy and are never overwritten from this instance: `limitPrices` (the copy's cache of the prices it sent), `marginCurrencies` / `marginCurrencyUnknown` (its own market read). The three
    # switches the copy flips by itself after a refusal (`marginOrderLookup`, `spotOrderIdFilter`, `estimateAsMutation`) are re-read from this
    # instance when the hosts change, because a refusal on one platform says nothing about the other. The session token and `_wallet_names`
    # also belong to the copy; both are dropped when the hosts or the key change.
    TWIN_OWN_OPTIONS = ('limitPrices', 'marginCurrencies', 'marginCurrencyUnknown')
    TWIN_SWITCHES = ('marginOrderLookup', 'spotOrderIdFilter', 'estimateAsMutation')
    # transport settings of the base class that the sync copy also uses; only those that exist in the installed CCXT are copied
    TWIN_ATTRIBUTES = ('apiKey', 'secret', 'enableRateLimit', 'rateLimit', 'timeout', 'verbose', 'userAgent', 'headers', 'proxy', 'proxies',
                       'proxy_url', 'proxyUrl', 'http_proxy', 'https_proxy', 'socks_proxy', 'httpProxy', 'httpsProxy', 'socksProxy',
                       'http_proxy_callback', 'https_proxy_callback', 'socks_proxy_callback', 'httpProxyCallback', 'httpsProxyCallback',
                       'socksProxyCallback', 'proxyUrlCallback', 'verify', 'validateServerSsl', 'validateClientSsl', 'requests_trust_env',
                       'aiohttp_trust_env')

    def sync_twin(self):
        """the sync copy, brought to the CURRENT state of this instance at every call: options, urls (live / demo), keys, timeout, rate limit,
        proxies and TLS settings. A session token obtained on other hosts (or for another key) is forgotten by the copy itself."""
        from ccxt_ouinex.ouinex import ouinex as ouinex_sync
        twin = getattr(self, '_sync_twin', None)
        if twin is None:
            twin = ouinex_sync({'apiKey': self.apiKey, 'secret': self.secret, 'enableRateLimit': self.enableRateLimit,
                                'timeout': self.timeout, 'options': copy.deepcopy(self.options)})
            self._sync_twin = twin
        hosts_before = twin.token_scope()
        for name in self.TWIN_ATTRIBUTES:
            if hasattr(self, name) and hasattr(twin, name):
                setattr(twin, name, copy.deepcopy(getattr(self, name)) if name in ('headers', 'proxies') else getattr(self, name))
        twin.urls = copy.deepcopy(self.urls)
        twin.isSandboxModeEnabled = getattr(self, 'isSandboxModeEnabled', False)
        hosts_changed = twin.token_scope() != hosts_before
        own = {k: twin.options.get(k) for k in self.TWIN_OWN_OPTIONS if k in twin.options}
        if not hosts_changed:
            own.update({k: twin.options[k] for k in self.TWIN_SWITCHES if k in twin.options})
        twin.options = copy.deepcopy(self.options)
        twin.options.update(own)
        if hosts_changed:
            twin._wallet_names = {}
            twin.markets = None  # the markets of the other platform are read again (copied below from this instance when it has them)
            twin.markets_by_id = None
        if self.markets and not twin.markets:
            twin.set_markets(list(self.markets.values()))
        return twin

    async def create_order(self, symbol, type, side, amount, price=None, params={}):
        """see the sync class: same behaviour (reduceOnly emulation, no replay after a network cut)"""
        return await asyncio.to_thread(self.sync_twin().create_order, symbol, type, side, amount, price, params)

    async def create_market_buy_order_with_cost(self, symbol, cost, params={}):
        """spot only, see the sync class"""
        return await asyncio.to_thread(self.sync_twin().create_market_buy_order_with_cost, symbol, cost, params)

    async def create_market_sell_order_with_cost(self, symbol, cost, params={}):
        """not supported, see the sync class: refused before anything is sent"""
        raise NotSupported(self.id + " create_market_sell_order_with_cost() is not supported: a sell is sized in the base currency. Use create_order(symbol, 'market', 'sell', amount) "
                           "with the amount in base units (cost / price, rounded down to the amount step with amount_to_precision). Nothing was sent")

    async def edit_order(self, id, symbol, type, side, amount=None, price=None, params={}):
        """not supported, see the sync class: refused before anything is sent"""
        raise NotSupported(self.id + ' edit_order() is not supported: cancel the order, then create a new one (the leverage is mandatory on the new order). Nothing was sent')

    async def cancel_order_with_client_order_id(self, clientOrderId, symbol=None, params={}):
        """not supported, see the sync class: refused before anything is sent"""
        raise NotSupported(self.id + ' cancel_order_with_client_order_id() is not supported: use cancel_order(id) with the id of the order. Nothing was sent')

    async def cancel_order(self, id, symbol=None, params={}):
        return await asyncio.to_thread(self.sync_twin().cancel_order, id, symbol, params)

    async def fetch_order(self, id, symbol=None, params={}):
        return await asyncio.to_thread(self.sync_twin().fetch_order, id, symbol, params)

    async def fetch_orders(self, symbol=None, since=None, limit=None, params={}):
        return await asyncio.to_thread(self.sync_twin().fetch_orders, symbol, since, limit, params)

    async def fetch_open_orders(self, symbol=None, since=None, limit=None, params={}):
        return await asyncio.to_thread(self.sync_twin().fetch_open_orders, symbol, since, limit, params)

    async def fetch_closed_orders(self, symbol=None, since=None, limit=None, params={}):
        return await asyncio.to_thread(self.sync_twin().fetch_closed_orders, symbol, since, limit, params)

    async def fetch_my_trades(self, symbol=None, since=None, limit=None, params={}):
        return await asyncio.to_thread(self.sync_twin().fetch_my_trades, symbol, since, limit, params)

    async def fetch_balance(self, params={}):
        return await asyncio.to_thread(self.sync_twin().fetch_balance, params)

    async def fetch_positions(self, symbols=None, params={}):
        return await asyncio.to_thread(self.sync_twin().fetch_positions, symbols, params)

    async def fetch_position(self, symbol, params={}):
        return await asyncio.to_thread(self.sync_twin().fetch_position, symbol, params)

    async def fetch_funding_history(self, symbol=None, since=None, limit=None, params={}):
        return await asyncio.to_thread(self.sync_twin().fetch_funding_history, symbol, since, limit, params)

    async def close_position(self, symbol, side=None, params={}):
        return await asyncio.to_thread(self.sync_twin().close_position, symbol, side, params)

    async def set_leverage(self, leverage, symbol=None, params={}):
        """EMULATED, see the sync class (stored in options.leverageBySymbol, no venue call)"""
        await self.load_markets()
        return self.emulated_set_leverage(leverage, symbol)

    async def fetch_leverage(self, symbol, params={}):
        await self.load_markets()
        return self.emulated_fetch_leverage(symbol)

    async def set_margin_mode(self, marginMode, symbol=None, params={}):
        return self.emulated_set_margin_mode(marginMode)

    async def fetch_wallets(self, params={}):
        return await asyncio.to_thread(self.sync_twin().fetch_wallets, params)


# Advanced orders: every public method of the sync class that is not already written above is available here as a coroutine that runs the
# sync twin in a thread (same delegation as create_order and the others). The list is explicit: a test compares it with the sync class.
ADVANCED_METHODS = (
    'create_stop_order', 'create_stop_limit_order', 'create_stop_market_order', 'create_trigger_order', 'create_stop_loss_order',
    'create_take_profit_order', 'create_trailing_percent_order', 'create_trailing_amount_order', 'create_order_with_take_profit_and_stop_loss',
    'create_oco_order', 'create_oto_order', 'create_twap_order', 'pause_twap_order', 'resume_twap_order', 'create_iceberg_order', 'create_scaled_order',
    'estimate_iceberg_order', 'estimate_scaled_order', 'set_stop_preset', 'set_trailing_preset', 'cancel_stop_preset', 'cancel_trailing_preset', 'fetch_child_orders',
    'fetch_stop_order', 'fetch_stop_orders', 'cancel_stop_order', 'fetch_oco_order', 'fetch_oco_orders', 'cancel_oco_order',
    'fetch_oto_order', 'fetch_oto_orders', 'cancel_oto_order', 'fetch_twap_order', 'fetch_twap_orders', 'cancel_twap_order',
    'fetch_iceberg_order', 'fetch_iceberg_orders', 'cancel_iceberg_order', 'fetch_scaled_order', 'fetch_scaled_orders', 'cancel_scaled_order',
)


def delegated(name):
    async def method(self, *args, **kwargs):
        return await asyncio.to_thread(getattr(self.sync_twin(), name), *args, **kwargs)
    method.__name__ = name
    method.__doc__ = 'see the sync class: ' + name
    return method


for _name in ADVANCED_METHODS:
    setattr(ouinex, _name, delegated(_name))
