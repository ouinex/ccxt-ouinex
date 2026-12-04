# -*- coding: utf-8 -*-
"""Connector for the Ouinex exchange, published by Ouinex. Not part of the CCXT project.

Synchronous class: public market data and the private API
(balance, orders, positions, funding, sub-wallets; perpetuals and spot).

Written in the style of the CCXT Python exchange classes (snake_case, safe_* helpers,
parse_* methods). Everything that is
not I/O lives in `base.OuinexBase`, shared with the async class.
"""

import contextlib
from collections import OrderedDict
import hashlib
import json
import math
import threading
import time

from ccxt.base.exchange import Exchange
from ccxt.base.decimal_to_precision import DECIMAL_PLACES, TRUNCATE, decimal_to_precision
from ccxt.base.errors import (
    ArgumentsRequired, AuthenticationError, BadRequest, BadSymbol, BaseError, ExchangeError, ExchangeNotAvailable, InvalidOrder, NetworkError, NotSupported,
    OrderNotFound, PermissionDenied, RateLimitExceeded, RequestTimeout,
)

from ccxt_ouinex.advanced import OuinexAdvanced
from ccxt_ouinex.advanced_base import OuinexAdvancedBase, SPOT_STOP_TYPES
from ccxt_ouinex.base import OuinexBase, TokenRefused
from ccxt_ouinex.private_base import (
    BALANCE_QUERY, margin_balance_query, CANCEL_MUTATION, CANCEL_WITH_SELECTION, CLOSE_POSITION_MUTATION, CLOSED_ORDERS_QUERY, CLOSED_POSITIONS_QUERY,
    FUNDING_QUERY, HISTORY_CACHE_TILES, OPEN_ORDERS_QUERY, PAGE, POSITIONS_QUERY, SIGNIN_MUTATION, PRIVATE_HAS, OuinexPrivateBase, create_mutation,
    ALL_WALLETS, MAIN_WALLET, WALLET_ID_PATTERN, WALLET_NAMES_FORBIDDEN, WALLETS_QUERY, LIGHT_PUBLIC_QUERY, ORDER_QUERY,
    SPOT_CANCEL_MUTATION, SPOT_CANCEL_WITH_SELECTION, SPOT_CREATE_MUTATION, spot_orders_query, PRIVATE_FEATURES,
)

try:
    from websockets.sync.client import connect as ws_connect
    from websockets.exceptions import WebSocketException
except ImportError:  # websockets is only needed for fetch_order_book
    ws_connect = None
    WebSocketException = OSError


class ouinex(OuinexAdvanced, OuinexAdvancedBase, OuinexPrivateBase, OuinexBase, Exchange):

    def describe(self):
        return self.deep_extend(super(ouinex, self).describe(), {
            'has': PRIVATE_HAS,
            'features': PRIVATE_FEATURES,
        })

    # ------------------------------------------------------------------ transport

    # implicit API methods (CCXT generates them per exchange in ccxt/abstract/; a standalone class defines them by hand)
    def spot_post_graphql(self, params={}):
        return self.request('graphql', ['spot', 'post'], 'POST', params)

    def margin_post_graphql(self, params={}):
        return self.request('graphql', ['margin', 'post'], 'POST', params)

    def fetch2(self, *args, **kwargs):
        """central guard: every exception raised from a request leaves with a redacted message, and CCXT's copies (`last_*`, history
        cache entries, whose error is that exception) are masked on the error path too. The arguments go through UNTOUCHED, whatever their
        shape: CCXT changed this signature within the 4.5 line (path, api, method, params, headers, body, config, then path, api, method,
        params, config), and its own request() calls it with the shape of its version: both forms are accepted"""
        try:
            response = super(ouinex, self).fetch2(*args, **kwargs)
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
            self.scrub_last()  # a retried request leaves its failed attempts in the cache
        return response

    def graphql_request(self, api, query, variables=None, token=None, no_retry=False):
        """single entry point for every GraphQL call: goes through the implicit API, hence the CCXT rate limiter"""
        request = self.graphql_payload(api, query, variables, token, no_retry)
        try:
            response = self.spot_post_graphql(request) if api == 'spot' else self.margin_post_graphql(request)
            return self.graphql_data(response)
        finally:
            if token is not None or query == SIGNIN_MUTATION:  # this request carried a secret (or returned the token): mask CCXT's copies
                self.scrub_last()

    # ------------------------------------------------------------------ time and status

    def fetch_time(self, params={}):
        """server time in ms, read from the HTTP Date header of a light public query (one request, SECOND resolution: the
        header is truncated to the second). The header is read from the instance, so do not call it from two threads at once."""
        self.graphql_request('margin', LIGHT_PUBLIC_QUERY)
        return self.time_from_headers(self.last_response_headers)

    def fetch_status(self, params={}):
        """CCXT status structure: 'ok' when a light public query answers, 'maintenance' on HTTP 5xx, 'error' otherwise (never raises)"""
        try:
            self.graphql_request('margin', LIGHT_PUBLIC_QUERY)
        except Exception as e:
            return self.status_from_error(e)
        return {'status': 'ok', 'updated': self.milliseconds(), 'eta': None, 'url': None, 'info': None}

    # ------------------------------------------------------------------ markets

    def fetch_markets(self, params={}):
        """retrieves all public markets: spot via instruments, swaps via margin_instruments"""
        spot_query, margin_query = self.markets_queries()
        spot = self.graphql_request('spot', spot_query)
        margin = self.graphql_request('margin', margin_query)
        return self.parse_markets_payload(spot, margin)

    def fetch_currencies(self, params={}):
        """retrieves public currencies (spot currencies, plus margin_currencies)"""
        spot_query, margin_query = self.currencies_queries()
        spot = self.graphql_request('spot', spot_query)
        margin = self.graphql_request('margin', margin_query)
        return self.parse_currencies_payload(spot, margin)

    # ------------------------------------------------------------------ tickers

    def fetch_ticker(self, symbol, params={}):
        """fetches the best bid / ask of a market (no 24h statistics are public)"""
        self.load_markets()
        market = self.market(symbol)
        tickers = self.fetch_tickers([market['symbol']], params)
        ticker = self.safe_dict(tickers, market['symbol'])
        if ticker is None:
            raise BadSymbol(self.id + ' fetch_ticker() found no price for ' + symbol)
        return ticker

    def fetch_quote_to_settle_rate(self, symbol, params={}):
        """float: how many units of the SETTLEMENT currency one unit of the market's QUOTE currency is worth (1.0 when they are
        the same, with no request). Read from the platform's own FX perpetuals: the mid ((bid + ask) / 2) of QUOTE/SETTLE, or
        1 / mid of SETTLE/QUOTE (USD and USDT are one unit). Without bid/ask (FX closed, weekend) the close of the route's last 1h candle,
        if not older than `options.settleRateMaxAgeHours` (72); which one was used: `settle_rate_source(symbol)`. It is an ESTIMATE made before an order: the exact rate of a fill is
        the `cross_quote_price` of that order (order['info']). Cached `options.settleRateTtl` seconds (60) per currency pair.
        NotSupported when no FX market routes the pair, ExchangeNotAvailable when the route has no bid/ask and no recent candle."""
        self.load_markets()
        key, route, invert = self.settle_rate_plan(self.market(symbol))
        if route is None:
            return 1.0
        rate = self.cached_settle_rate(key)
        if rate is None:
            try:
                ticker = self.fetch_ticker(route, params)
            except BadSymbol:  # the platform sends no price row for that route: same answer as a row without bid/ask
                ticker = {}
            try:
                rate = self.settle_rate_from_ticker(ticker, route, invert)
                self.store_settle_rate(key, rate)
            except ExchangeNotAvailable:  # no bid/ask (weekend): the close of the route's last 1h candle, if recent enough
                bars = self.fetch_ohlcv(route, '1h', None, self.settle_rate_candle_limit())
                rate = self.settle_rate_from_candles(key, bars, route, invert)
        return rate

    def fetch_quote_to_settle_rates(self, symbols=None, params={}):
        """{symbol: rate} for many contract markets with ONE price request (symbols None = every swap): what a start-up needs
        (a market-by-market loop is slowed by the connector's rate limit). Same rates, same cache as `fetch_quote_to_settle_rate`;
        a market whose rate cannot be read is ABSENT from the answer: call the single method for it to get the reason."""
        self.load_markets()
        by_symbol, routes = self.settle_rates_batch_plan(symbols)
        tickers = self.fetch_tickers([r[0] for r in routes.values()], params) if routes else {}
        candles = {}
        for key, route in self.settle_rates_missing_prices(routes, tickers).items():  # no bid/ask (weekend): last 1h candle, one request per route
            try:
                candles[key] = self.fetch_ohlcv(route, '1h', None, self.settle_rate_candle_limit())
            except ExchangeError:
                pass
        return self.settle_rates_from_tickers(by_symbol, routes, tickers, candles)

    def fetch_tickers(self, symbols=None, params={}):
        """fetches best bid / ask for several markets; no symbols = every market of options.defaultType"""
        self.load_markets()
        symbols, types = self.tickers_plan(symbols)
        swap_data = self.graphql_request('margin', self.SWAP_TICKERS_QUERY) if 'swap' in types else None
        spot_data = self.graphql_request('spot', self.SPOT_TICKERS_QUERY) if 'spot' in types else None
        return self.parse_tickers_payload(swap_data, spot_data, symbols)

    # ------------------------------------------------------------------ OHLCV

    def fetch_ohlcv(self, symbol, timeframe='1m', since=None, limit=None, params={}):
        """fetches OHLCV bars (public chart datafeed). Bars are stamped with their OPEN time, UTC.
        `limit` bars are returned when they exist: the first `limit` bars from `since` when it is given, otherwise the last `limit` bars up to now
        (the bar being built included). Fewer come back when the market was closed or the history is missing."""
        self.load_markets()
        market = self.market(symbol)
        api, query, variables, key, limit = self.ohlcv_request(market, timeframe, since, limit)
        data = self.graphql_request(api, query, variables)
        return self.parse_ohlcv_payload(data, key, market, timeframe, since, limit)

    # ------------------------------------------------------------------ order book

    def ws_snapshot(self, api, query, variables):
        """one-shot GraphQL subscription (graphql-transport-ws): connection_init, subscribe, first 'next', complete"""
        if ws_connect is None:
            raise NotSupported(self.id + ' fetch_order_book() needs the websockets package (pip install websockets)')
        timeout = self.safe_integer(self.options, 'wsTimeout', 10000) / 1000
        self.throttle(1)
        state = {}
        try:
            with ws_connect(self.ws_url(api), subprotocols=['graphql-transport-ws'], open_timeout=timeout, close_timeout=2) as ws:
                ws.send(self.json({'type': 'connection_init'}))
                deadline = time.time() + timeout
                while True:
                    remaining = deadline - time.time()
                    if remaining <= 0:
                        raise TimeoutError('deadline')
                    message = json.loads(ws.recv(timeout=remaining))
                    to_send, data = self.ws_step(message, state, query, variables, api)
                    for out in to_send:
                        try:
                            ws.send(out)
                        except Exception:
                            if data is None:
                                raise
                    if data is not None:
                        return data
        except TimeoutError:
            raise RequestTimeout(self.id + ' order book snapshot timed out after ' + str(timeout) + 's')
        except (OSError, WebSocketException) as e:
            raise NetworkError(self.id + ' websocket error ' + str(e))

    def fetch_order_book(self, symbol, limit=None, params={}):
        """order book snapshot, emulated with a one-shot websocket subscription (the venue has no query for it)"""
        self.load_markets()
        market = self.market(symbol)
        api, query, key = self.order_book_request(market)
        data = self.ws_snapshot(api, query, {'i': market['id']})
        return self.finish_order_book(data, key, market['symbol'], limit)

    # ================================================================== PRIVATE API
    #
    # Token doctrine. The venue can condemn a session token without notice (HTTP 200 + AUTH_TOKEN_NOT_AUTHORIZED or
    # AUTH_GUARD_JWT_TOKEN_NOT_AUTHORIZED). On the FIRST refusal the connector signs in again, and never replays the same token:
    #   * a QUERY is replayed ONCE with the new token (a second refusal surfaces);
    #   * a MUTATION is NOT replayed: the token is renewed, `AuthenticationError` is raised, the caller reads the state.
    # A mutation is never replayed by the transport either (see no_retry).

    def signin(self):
        """service_signin on the SPOT host (the key works there); the JWT is valid on both hosts"""
        self.check_required_credentials()
        self._ouinex_jwt = None  # a stale token must not travel with the sign-in
        data = self.graphql_request('spot', SIGNIN_MUTATION, {'k': self.apiKey, 's': self.secret}, None, True)
        signed = self.safe_dict(data, 'service_signin')
        token = self.safe_string(signed or {}, 'jwt')
        if token is None:
            raise AuthenticationError(self.id + ' sign-in returned no token')
        self.remember_token(token)  # a private attribute, never an option (options are printed and copied)
        return token

    def ensure_token(self):
        if self._ouinex_jwt is not None and self._ouinex_jwt_scope != self.token_scope():
            self._ouinex_jwt = None  # the hosts (live / demo) or the key changed since the sign-in: the old token is forgotten, never sent elsewhere
            self._ouinex_jwt_scope = None
            self._wallet_names = {}  # wallet names, margin currencies and resting limit prices of the other platform / account are not this one's
            for name in ('marginCurrencies', 'marginCurrencyUnknown', 'limitPrices'):
                self.options[name] = {}  # leverageBySymbol is a setting of the user: it stays
        if self._ouinex_jwt is None:
            self.signin()
        return self._ouinex_jwt

    def account_key(self):
        """the local identity of the account: a short fingerprint of the API key. It keys the caches and the write lock of this process; it is never logged and never sent"""
        return hashlib.sha256(str(self.apiKey).encode('utf-8')).hexdigest()[:16]

    def private_graphql(self, api, query, variables=None, mutation=False):
        self.ensure_token()
        try:
            return self.graphql_request(api, query, variables, self._ouinex_jwt, mutation)
        except TokenRefused as e:
            self._ouinex_jwt = None
            self.signin()  # fresh token for what follows, whatever happens to this call
            if mutation:
                raise AuthenticationError(self.id + ' the session token was refused during a mutation: signed in again, the mutation was NOT replayed, '
                                          'read the order and position state before sending it again (' + str(e) + ')')
            return self.graphql_request(api, query, variables, self._ouinex_jwt, False)  # one replay, new token

    # ------------------------------------------------------------------ wallets
    #
    # One account, one key, several wallets: MAIN (the main wallet) and sub-wallets created in the Ouinex application. A
    # sub-wallet is addressed by its ID (an UUID), never by its name. Margin, balance, orders and positions are per wallet,
    # and positions are NOT netted across wallets. params.walletId > options.walletId > MAIN. 'all' (reads only) = every wallet.

    def wallet_ids_cache(self):
        cache = getattr(self, '_wallet_names', None)
        if cache is None or getattr(self, '_wallet_names_scope', None) != self.token_scope():
            cache = {}  # first use, or the hosts (live / demo) or the key changed since the names were read
            self._wallet_names = cache
            self._wallet_names_scope = self.token_scope()
        return cache

    def configured_wallet(self, params={}):
        """the raw setting, before any resolution: params.accountId > params.walletId > params.wallet_id >
        options.accountId > options.walletId > MAIN. `accountId` and
        `walletId` are the portable names. `wallet_id` is an extra alias of THIS package: a script that must stay portable uses
        `accountId` or `walletId` (a name that is ignored would send the order to MAIN)."""
        raw = (self.safe_string(params, 'accountId')
               or self.safe_string(params, 'walletId')
               or self.safe_string(params, 'wallet_id')
               or self.safe_string(self.options, 'accountId')
               or self.safe_string(self.options, 'walletId'))
        return raw.strip() if raw is not None and raw.strip() != '' else MAIN_WALLET

    def resolve_wallet(self, params={}):
        """-> 'MAIN', an UUID, or 'all' (no request for these). Anything else is a wallet NAME, resolved to its id through the
        `wallets` query (the key needs the permission to read wallets; cached). BadRequest when the key may not read it,
        when no wallet has this name, or when several do (the message lists their ids)."""
        raw = self.configured_wallet(params)
        if raw == MAIN_WALLET:
            return MAIN_WALLET
        if raw.lower() == ALL_WALLETS:
            return ALL_WALLETS
        if WALLET_ID_PATTERN.match(raw):
            return raw
        cache = self.wallet_ids_cache()
        if 'by_name' not in cache:
            try:
                cache['by_name'] = self.read_wallet_names()
            except PermissionDenied:
                cache['by_name'] = None  # remembered: no second request with a key that may not read names
        wallets = cache['by_name']
        if wallets is None:
            raise BadRequest(self.id + ' ' + WALLET_NAMES_FORBIDDEN)
        ids = self.match_wallets_by_name(wallets, raw)
        if len(ids) == 0:
            raise BadRequest(self.id + ' this account has no wallet with that name: use the exact name or the id of one of its wallets (fetch_wallets() lists them; '
                             "'python -m ccxt_ouinex doctor --wallet NAME' checks one). Platform data: no sub-wallet is called " + raw + ' on this account')
        if len(ids) > 1:
            raise BadRequest(self.id + ' two wallets share this name: address the one you mean by its id (' + ', '.join(ids) + '). Platform data: several wallets are called ' + raw)
        return ids[0]

    def read_wallet_names(self):
        data = self.private_graphql('spot', WALLETS_QUERY)
        rows = self.safe_list(self.safe_dict(data, 'wallets', {}), 'wallets', [])
        return [{'id': self.safe_string(r, 'wallet_id'), 'name': self.safe_string(r, 'name')} for r in rows if isinstance(r, dict)]

    def fetch_wallets(self, params={}):
        """the wallets of the account: [{id, name, isMain, balances: {currency: {free, total, exposed}}}]. Balances come from
        accounts_balances (one row per wallet and currency). `name` is None when the key may not read `wallets`
        (forbidden without the permission): use the id."""
        self.load_markets()
        data = self.private_graphql('spot', BALANCE_QUERY)
        balances = self.safe_list(data, 'accounts_balances', [])
        names = None
        if self.wallet_ids_cache().get('by_name', 0) is not None:  # None = already known forbidden: do not ask again
            try:
                names = self.safe_list(self.safe_dict(self.private_graphql('spot', WALLETS_QUERY), 'wallets', {}), 'wallets', [])
            except PermissionDenied:
                self.wallet_ids_cache()['by_name'] = None  # the key may not read wallets: remembered
        return self.parse_wallets_payload(balances, names)

    def wallets_to_read(self, wallet):
        """the wallet ids a read goes through: one, or every known wallet (MAIN first) for 'all'"""
        if wallet != ALL_WALLETS:
            return [wallet]
        return [w['id'] for w in self.fetch_wallets()]

    def pages(self, api, query, key, variables, max_pages, stop=None):
        """pages of PAGE rows until a short page, max_pages, or stop(chunk) is true (a search that found what it looks for
        must not read the whole history: each page is one request)"""
        rows = []
        for page in range(0, max_pages):
            data = self.private_graphql(api, query, self.extend(variables, {'p': {'offset': page * PAGE, 'limit': PAGE}}))
            chunk = self.safe_list(data, key, [])
            rows = self.array_concat(rows, chunk)
            if len(chunk) < PAGE or (stop is not None and stop(chunk)):
                break
        return rows

    _tile_cache = OrderedDict()  # (account, wallet, list, time_from, time_to) -> rows of a tile that ended long ago; class level, in process, bounded (HISTORY_CACHE_TILES)
    _tile_cache_guard = threading.Lock()

    def tiled_pages(self, api, query, key, variables, max_pages, stop=None, since=None, until=None, id_of=None, method='history', cache=False):
        """THE reader of every history list that is asked for a time window (`dateRange`): the window [since, until] is cut by history_tiles (a window up to options.historyTileDays,
        3 by default, is ONE window; a wider one is split on a fixed UTC grid, newest first, 1 s overlap) because a wide window can come back incomplete without an error.
        Each tile is paged to its end (max_pages is the cap PER TILE); the rows are merged in the order read (tiles newest first, each tile in the platform's order) and de-duplicated by
        `id_of` (a field name or a function of the row; the FIRST occurrence is kept; a row without id is always kept). `variables` must not hold `d`.
        stop(chunk): the same early stop as `pages`, and it ends the whole read at the first tile that matches. ONLY for the search of ONE object: a read that sums fills or fees, or
        that returns a list, must never pass it (a sum could be cut at a tile boundary).
        cache=True: the rows of a tile that ended more than options.historyCacheMinutes (60) ago are kept in process (key: account, wallet, list, exact bounds) and not asked again. Only
        for a list that is booked at a moment and never added to afterwards (the funding rows); NEVER for orders or positions (what their dateRange filters on is not guaranteed)."""
        rows = []
        seen = {}
        horizon = self.milliseconds() - int(self.safe_number(self.options, 'historyCacheMinutes', 60) * 60000)
        for window in self.history_tiles(since, until, method):
            cache_key = (self.account_key(), self.safe_string(variables, 'w'), key, window['time_from'], window['time_to'])
            chunk = None
            if cache and self.parse8601(window['time_to'].replace(' ', 'T') + 'Z') <= horizon:
                with ouinex._tile_cache_guard:
                    chunk = ouinex._tile_cache.get(cache_key)
                    if chunk is not None:
                        ouinex._tile_cache.move_to_end(cache_key)
            if chunk is None:
                chunk = self.pages(api, query, key, self.extend(variables, {'d': window}), max_pages, stop)
                if cache and self.parse8601(window['time_to'].replace(' ', 'T') + 'Z') <= horizon:
                    with ouinex._tile_cache_guard:
                        ouinex._tile_cache[cache_key] = list(chunk)
                        while len(ouinex._tile_cache) > HISTORY_CACHE_TILES:
                            ouinex._tile_cache.popitem(last=False)
            for row in chunk:
                row_id = id_of(row) if callable(id_of) else (self.safe_string(row, id_of) if id_of is not None else None)
                if row_id is not None:
                    if row_id in seen:
                        continue
                    seen[row_id] = True
                rows.append(row)
            if stop is not None and stop(chunk):
                break
        return rows

    # ------------------------------------------------------------------ balance

    def fetch_balance(self, params={}):
        """accounts_balances (SPOT host): one row per (wallet, currency); only the rows of the resolved wallet are kept
        (params.walletId > options.walletId > MAIN). params.walletId = 'all' sums every wallet. Every row stays in info.
        type spot: the raw currencies, no conversion.
        type swap (the default, also options.defaultType), ONE wallet: the balance is shown in the wallet's MARGIN currency (a user whose platform is in rand sees rand).
        The margin currency is the `margin_currency_id` of an open position of the wallet, else of its most recent order (open list, then closed list; info.margin_currency_source
        'position' | 'order'). Margin currency other than USDT (ZAR...): ONE entry under its code from margin_balance_details (total = equity, free = free_balance, used = total - free),
        no `USD` entry. USDT: as always (USDT shown as USD, no USDT entry, info.collateral_currency = 'USDT', the currencies held). Unknown (flat wallet with no history): the
        currencies held as before (the `USD` entry stays, empty when no USDT is held: callers can rely on it), info.margin_currency None.
        A wallet with no position and no order at all is remembered as `unknown` for options.marginCurrencyRetryMs (default 300000): during that delay fetch_balance reads the
        balance only (one request, as before). A successful order of this instance on the wallet clears that memory. A FAILED read of the currency is not remembered.
        Reading margin_balance_details of a known non-USDT wallet: a TRANSIENT failure (NetworkError and its subclasses: timeout, unavailable, rate limit) is RAISED (masked, same class),
        never answered with the other currency; a DURABLE one (permission, schema, no row) gives the balance of before (the currencies held, USDT shown as USD) and the masked reason in
        info.margin_balance_error, the same on every call. A failed read of the currency itself also gives the balance of before. walletId 'all' and type spot: unchanged, no extra request."""
        self.load_markets()
        wallet = self.resolve_wallet(params)
        kind = self.safe_string(params, 'type', self.safe_string(self.options, 'defaultType', 'swap'))
        data = self.private_graphql('spot', BALANCE_QUERY)
        if kind == 'spot' or wallet == ALL_WALLETS:
            return self.parse_balance_payload(data, wallet, kind)
        code, source, error, detail = None, None, None, None
        try:
            code, source = self.wallet_margin_currency(wallet)
        except Exception as e:  # a comfort read never raises and never gives a wrong balance
            error = self.redact(str(e))
        if error is None and code is not None and code != 'USDT':
            try:
                detail = self.read_margin_balance_row(wallet)
            except NetworkError as e:  # transient: the balance must not flip between two currencies from one call to the next. Raised, masked, same class
                self.redact_error(e)
                raise
            except Exception as e:  # durable (permission, schema, no row): the balance of before, the same one every time
                error = self.redact(str(e))
        if detail is not None:
            return self.parse_margin_balance(data, detail, code, source, wallet)
        balance = self.parse_balance_payload(data, wallet, kind)  # unknown currency or a failed read: today's behaviour (the `USD` entry stays, empty when no USDT is held: Freqtrade reads it)
        balance['info']['margin_currency'] = code if error is None else None
        balance['info']['margin_currency_source'] = source if error is None else None
        if error is not None:
            balance['info']['margin_balance_error'] = error
        return balance

    def wallet_margin_currency(self, wallet):
        """(code, source) of the margin currency of ONE wallet, or (None, None): `margin_currency_id` of an open position, else of the most recent order
        (the open list, then the closed list, newest first). Bounded: one request each, the first rows only, never a history read; remembered once found (options.marginCurrencies). USDT stays 'USDT' here."""
        account = self.account_key()
        known = self.safe_dict(self.options, 'marginCurrencies', {})  # a wallet's margin currency does not change: found once, never read again by this instance
        remembered = self.safe_list(known, account + ':' + wallet)
        if remembered is not None:
            return remembered[0], remembered[1]
        unknown = self.safe_dict(self.options, 'marginCurrencyUnknown', {})  # negative memory: a wallet with no position and no order, until this time (ms)
        until = self.safe_integer(unknown, account + ':' + wallet)
        if until is not None and self.milliseconds() < until:
            return None, None
        found = self.wallet_margin_currency_read(wallet)  # a failed read raises: nothing is remembered
        if found[0] is not None:
            known[account + ':' + wallet] = [found[0], found[1]]
            self.options['marginCurrencies'] = known
            unknown.pop(account + ':' + wallet, None)
        else:
            unknown[account + ':' + wallet] = self.milliseconds() + self.safe_integer(self.options, 'marginCurrencyRetryMs', 300000)
        self.options['marginCurrencyUnknown'] = unknown
        return found

    def forget_unknown_margin_currency(self, wallet):
        """an order was created on this wallet: it now has a margin currency to find, so the negative memory ends"""
        unknown = self.safe_dict(self.options, 'marginCurrencyUnknown', {})
        unknown.pop(self.account_key() + ':' + wallet, None)

    def wallet_margin_currency_read(self, wallet):
        first = self.safe_list(self.private_graphql('margin', POSITIONS_QUERY, {'w': wallet, 'p': {'offset': 0, 'limit': 1}}), 'open_margin_positions', [])
        code = self.margin_code_of(first)
        if code is not None:
            return code, 'position'
        for query, key in ((OPEN_ORDERS_QUERY, 'open_margin_orders'), (CLOSED_ORDERS_QUERY, 'closed_margin_orders')):
            rows = self.safe_list(self.private_graphql('margin', query, {'w': wallet, 'p': {'offset': 0, 'limit': 10}}), key, [])
            rows = sorted([r for r in rows if self.safe_string(r, 'margin_currency_id') is not None], key=lambda r: self.safe_string(r, 'created_at_iso') or '', reverse=True)
            code = self.margin_code_of(rows)
            if code is not None:
                return code, 'order'
        return None, None

    def margin_code_of(self, rows):
        for i in range(0, len(rows)):
            raw = self.safe_string(rows[i], 'margin_currency_id')
            if raw is not None:
                return self.safe_currency_code(raw)
        return None

    def read_margin_balance_row(self, wallet):
        """the margin_balance_details row of THIS wallet (matched on wallet_id, never taken blindly: another wallet's row, or none, is an error)"""
        data = self.private_graphql('margin', margin_balance_query(wallet))
        rows = self.safe_list(data, 'margin_balance_details', [])
        for i in range(0, len(rows)):
            if self.row_wallet(rows[i]) == wallet:
                return rows[i]
        raise ExchangeError(self.id + ' margin_balance_details returned no row for wallet ' + wallet)

    # ------------------------------------------------------------------ positions

    def mark_prices(self):
        """mid of the PUBLIC bid/ask by instrument id (the only 'price of the day' there is)"""
        data = self.graphql_request('margin', self.SWAP_TICKERS_QUERY)
        marks = {}
        rows = self.safe_list(data, 'margin_instruments_prices', [])
        for i in range(0, len(rows)):
            bid = self.safe_number(rows[i], 'bid')
            ask = self.safe_number(rows[i], 'ask')
            if bid is not None and ask is not None and math.isfinite(bid) and math.isfinite(ask) and bid > 0 and ask > 0:  # a 0 or infinite side is no price
                marks[self.safe_string(rows[i], 'margin_instrument_id')] = (bid + ask) / 2
        return marks

    def open_position_rows(self, wallet):
        """raw open positions of one wallet, or of all of them; each row carries its wallet_id"""
        rows = []
        for w in self.wallets_to_read(wallet):
            chunk = self.pages('margin', POSITIONS_QUERY, 'open_margin_positions', {'w': w},
                               self.safe_integer(self.options, 'maxPositionPages', 10))
            for i in range(0, len(chunk)):
                rows.append(chunk[i] if self.safe_string(chunk[i], 'wallet_id') is not None else self.extend(chunk[i], {'wallet_id': w}))
        return rows

    def fetch_positions(self, symbols=None, params={}):
        """open positions of the resolved wallet (params.walletId > options.walletId > MAIN); walletId 'all' = every wallet.
        The wallet_id is ALWAYS sent: without it the venue returns the MAIN positions only. info.wallet_id on each position.
        notional = amount x mid price of the day, in the MARGIN currency of the position (the currency its margin and
        P&L are booked in, `info.margin_currency_id`: USD for a USDT wallet, the wallet's own currency, ZAR..., otherwise): converted at the mid of the FX
        markets, read in the same price request (no extra request); None when a price is missing. No liquidation price on the venue.
        The public prices only feed markPrice / notional: if they cannot be read the positions are still returned with both None (a stop or an exit never waits on a price read)."""
        self.load_markets()
        symbols = self.market_symbols(symbols)
        rows = self.open_position_rows(self.resolve_wallet(params))
        if len(rows) == 0:
            return []
        try:
            marks = self.mark_prices()
        except BaseError:  # the public prices only feed markPrice / notional (parse_position handles a None mark): a stop or an exit never waits on a price read
            marks = {}
        result = []
        for i in range(0, len(rows)):
            instrument_id = self.safe_string(rows[i], 'instrument_id')
            hops = self.position_notional_hops(self.safe_market_custom(instrument_id, 'swap'), self.safe_string(rows[i], 'margin_currency_id'), marks)
            position = self.parse_position(rows[i], marks.get(instrument_id), hops)
            if symbols is None or position['symbol'] in symbols:
                result.append(position)
        return result

    def fetch_position(self, symbol, params={}):
        """the position of ONE symbol in the resolved wallet (params.walletId > options.walletId > MAIN). No open position: a flat structure
        (contracts 0, side None, info {}). walletId 'all' with positions of that symbol in several wallets: BadRequest naming them."""
        self.load_markets()
        market = self.market(symbol)
        found = self.fetch_positions([market['symbol']], params)
        if len(found) > 1:
            wallets = [self.safe_string(self.safe_dict(p, 'info', {}), 'wallet_id', '?') for p in found]
            raise BadRequest(self.id + ' fetch_position() ' + symbol + ' is open in several wallets (' + ', '.join(wallets) + '): name one with params.walletId')
        if len(found) == 1:
            return found[0]
        return self.safe_position({'info': {}, 'symbol': market['symbol'], 'contracts': 0, 'side': None, 'hedged': False, 'marginMode': 'cross'})

    # ------------------------------------------------------------------ orders

    def order_rows_of(self, closed, wallet, stop=None, since=None, method='fetch_orders', until=None):
        """raw orders of ONE wallet: the venue returns MAIN rows only when wallet_id is absent, so it is always sent.
        stop(chunk): end the paging early (the closed list comes newest first). ONLY for the search of ONE object: never for a read that sums fills or fees or returns a list.
        until (ms, with since): the end of the window (default now + 60 s).
        since (closed list only): the platform filters on dateRange [since, now]. The window is read in tiles (tiled_pages: a wide
        window can come back incomplete without an error) and each tile to its end (options.maxWindowOrderPages per tile, a safety cap); the bound of options.maxOrderPages (1 000 orders) does not apply
        inside it. Without `since` the closed list is read WITHOUT a window: the platform's default window and the last options.maxOrderPages x 100 orders."""
        variables = {'w': wallet}
        max_pages = self.safe_integer(self.options, 'maxOrderPages', 10)
        query = CLOSED_ORDERS_QUERY if closed else OPEN_ORDERS_QUERY
        key = 'closed_margin_orders' if closed else 'open_margin_orders'
        if closed and since is not None:
            return self.tiled_pages('margin', query, key, variables, self.safe_integer(self.options, 'maxWindowOrderPages', 100), stop, since, until, 'margin_order_id', method)
        return self.pages('margin', query, key, variables, max_pages, stop)

    def order_rows(self, closed, params={}, since=None, method='fetch_orders'):
        """raw orders of the resolved wallet; walletId 'all' = one query per known wallet (MAIN first)"""
        rows = []
        for wallet in self.wallets_to_read(self.resolve_wallet(params)):
            rows = self.array_concat(rows, self.order_rows_of(closed, wallet, None, since, method))
        return rows

    def parse_orders_filtered(self, rows, closed, symbol, since, limit, spot=False):
        market = self.market(symbol) if symbol is not None else None
        orders = []
        for i in range(0, len(rows)):
            if market is not None and self.safe_string(rows[i], 'instrument_id') != market['id']:
                continue
            order = self.parse_spot_order(rows[i], closed) if spot else self.parse_order(rows[i], None, closed)
            if since is not None and order['timestamp'] is not None and order['timestamp'] < since:
                continue
            orders.append(order)
        orders = self.sort_by(orders, 'timestamp')
        if limit is not None:
            orders = orders[-limit:]
        return orders

    def last_orders(self, orders, limit):
        orders = self.sort_by(orders, 'timestamp')
        return orders[-limit:] if limit is not None else orders

    def fetch_open_orders(self, symbol=None, since=None, limit=None, params={}):
        """swap: open_margin_orders. SPOT (a spot symbol, or params.type = 'spot' without symbol): open_orders of the resolved wallet
        (walletId 'all' = every wallet), params.clientOrderId keeps one client id.
        Spot lag: the open list is current, the client-id filter can lag on a just-completed order.
        Perpetual lists are current."""
        self.load_markets()
        spot = self.is_spot_request(symbol, params)
        if self.is_trigger_request(params):  # stops (and the other advanced objects with params.advancedType); spot: the spot stop orders (params.advancedType 'conditional': conditional orders)
            if spot:
                return self.fetch_spot_trigger_list('open', symbol, since, limit, params)
            return self.fetch_trigger_orders('open', symbol, since, limit, params)
        if spot:
            return self.fetch_spot_orders_list(False, symbol, since, limit, params)
        orders = self.filter_advanced_children(self.parse_orders_filtered(self.order_rows(False, params), False, symbol, since, None), params)  # children are dropped BEFORE the limit cut
        return self.last_orders(orders, limit)

    def fetch_closed_orders(self, symbol=None, since=None, limit=None, params={}):
        """with `since`: the platform filters on the window [since, now], read in 3-day tiles (options.historyTileDays; a wide window can come back incomplete without an error) and
        every page of each tile is read (no 1 000-order bound); a `since` older than options.maxHistoryDays (400) is clamped to it, with one warning. Without
        `since`: the last maxOrderPages x 100 closed orders only (newest first) inside the platform's default window, then sorted here.
        SPOT (a spot symbol, or params.type = 'spot' without symbol): closed_orders of the resolved wallet; `since` is applied here (paging stops
        at the first page that holds an older order), the last maxOrderPages x 100 closed orders at most.
        Spot lag: the unfiltered list can show a completed order late, and some CANCELLED orders may not appear
        in it: read an order with fetch_order by id, which is immediate and complete."""
        self.load_markets()
        spot = self.is_spot_request(symbol, params)
        if self.is_trigger_request(params):
            if spot:
                return self.fetch_spot_trigger_list('closed', symbol, since, limit, params)
            return self.fetch_trigger_orders('closed', symbol, since, limit, params)
        if spot:
            return self.fetch_spot_orders_list(True, symbol, since, limit, params)
        orders = self.filter_advanced_children(self.parse_orders_filtered(self.order_rows(True, params, since, 'fetch_closed_orders'), True, symbol, since, None), params)  # children are dropped BEFORE the limit cut
        return self.last_orders(orders, limit)

    def fetch_orders(self, symbol=None, since=None, limit=None, params={}):
        """open + closed orders. SPOT lists can lag behind a fill: a completed order can show late and some cancelled orders
        may not show; fetch_order by id is the reliable read. Perpetual lists are current."""
        self.load_markets()
        spot = self.is_spot_request(symbol, params)
        if self.is_trigger_request(params):
            if spot:
                return self.fetch_spot_trigger_list('all', symbol, since, limit, params)
            return self.fetch_trigger_orders('all', symbol, since, limit, params)
        by_id = {}
        for closed in (True, False):  # an order seen in both lists (moved between the two reads) is kept as OPEN-listed version last
            if spot:
                orders = self.fetch_spot_orders_list(closed, symbol, since, None, params)
            else:
                orders = self.parse_orders_filtered(self.order_rows(closed, params, since), closed, symbol, since, None)
            for i in range(0, len(orders)):
                by_id[orders[i]['id']] = orders[i]
        result = self.filter_advanced_children(self.sort_by(list(by_id.values()), 'timestamp'), params)
        return result[-limit:] if limit is not None else result

    def fetch_order(self, id, symbol=None, params={}):
        """ONE request, whatever the age of the order and its wallet: margin_order(margin_order_id). The row carries
        its wallet (info.wallet_id); open or closed comes from its status. Only when the platform says "Margin order not found" (a just-created
        order may not be indexed yet) the lists are scanned ONCE: the open orders, then the first closed pages (at most options.maxOrderPages
        x 100), the wallet asked for first, then the other known wallets. Any other error is raised, with no fallback. OrderNotFound when absent.
        SPOT (a spot symbol, or params.type = 'spot'): by id, or by params.clientOrderId (id may then be empty), in the resolved wallet only
        (walletId 'all' = every wallet); there is no single spot order query, the open then the closed list are read with the filter arguments.
        An order not listed yet is OrderNotFound: the caller retries.
        Spot: by id it is immediate and complete (completed and cancelled orders); by clientOrderId a just-completed
        market order can appear late, and a client id may match several orders:
        that is an ExchangeError, read them by id."""
        self.load_markets()
        spot = self.is_spot_request(symbol, params)
        if not spot and self.parse_synthetic_stop_id(id) is not None:  # the stop of a POSITION: <position id>:sl | :tp | :sltp | :trail (see create_order)
            return self.fetch_position_stop(id, symbol, params)
        if self.is_trigger_request(params):  # Freqtrade sends params.stop for a stop-loss order
            if spot:
                if self.is_conditional_request(params):
                    return self.fetch_conditional_order(id, symbol, params)
                return self.fetch_spot_order(id, symbol, params)  # a spot stop order is an ordinary spot order
            return self.fetch_advanced_order(self.advanced_kind_of(params, 'stop'), id, symbol, params)
        if spot:
            return self.fetch_spot_order(id, symbol, params)
        if self.safe_bool(self.options, 'marginOrderLookup', True):
            try:
                data = self.private_graphql('margin', ORDER_QUERY, {'i': str(id)})
                row = self.safe_dict(data, 'margin_order')
                if row is not None and self.safe_string(row, 'margin_order_id') is not None:
                    if self.safe_string(row, 'wallet_id') is None:
                        row = self.extend(row, {'wallet_id': MAIN_WALLET})
                    return self.parse_order(row, None, self.is_closed_row(row))
            except OrderNotFound:
                pass
            except PermissionDenied:
                # a key created without the permission behind margin_order: the order lists (required permissions) still work.
                # Remembered, so the refused query is not sent again on every call.
                self.options['marginOrderLookup'] = False
        return self.scan_for_order(id, params)

    def advanced_id_hint(self):
        """appended to the OrderNotFound of a perpetual id read or cancelled WITHOUT params.trigger: the id may be a stop entry or another advanced order, which only params.trigger
        reaches. A message only: no request, no guess."""
        return (' | if the id is a stop entry or another advanced order, pass params.trigger = True (or use fetch_stop_order / cancel_stop_order); another kind also needs '
                'params.advancedType (iceberg, twap, ...), or its own method (fetch_iceberg_order / cancel_iceberg_order, fetch_twap_order / cancel_twap_order)')

    def scan_for_order(self, id, params):
        """fallback of fetch_order: the open orders, then the closed list WITHOUT a window (the platform's default window, at most options.maxOrderPages x 100 orders, newest
        first). An order older than that is `not found` here (the margin_order query by id has no such limit and is read first)."""
        wallet = self.resolve_wallet(params)
        wallets = self.wallets_to_read(wallet)
        searched = list(wallets)
        for step in range(0, 2):
            for w in wallets:
                for closed in (False, True):
                    # stop paging as soon as the order is seen
                    rows = self.order_rows_of(closed, w, lambda chunk: any(self.safe_string(r, 'margin_order_id') == id for r in chunk))
                    for i in range(0, len(rows)):
                        if self.safe_string(rows[i], 'margin_order_id') == id:
                            return self.parse_order(rows[i], None, closed)
            if step == 0:  # not in the wallet asked for: an order id is unique, look in the other known wallets too
                wallets = [w for w in self.wallets_to_read(ALL_WALLETS) if w not in searched]
                if len(wallets) == 0:
                    break
        raise OrderNotFound(self.id + ' fetch_order() order ' + str(id) + ' not found (margin_order, the open orders, nor the last ' +
                            str(self.safe_integer(self.options, 'maxOrderPages', 10) * PAGE) + ' closed orders)' + self.advanced_id_hint())

    # ------------------------------------------------------------------ write lock
    #
    # One lock per (account, wallet), shared by every instance of this process (class level): the orders of ONE wallet leave one at
    # a time. The platform answers messages when two requests on the same wallet collide, and the async class runs the sync twin in
    # threads: the lock keeps the requests of this process apart. It serialises, nothing more (no delay). It does NOT protect across
    # processes: one wallet = one bot process. Reads never take it.

    _write_locks = {}
    _write_locks_guard = threading.Lock()

    @contextlib.contextmanager
    def write_lock(self, wallet):
        key = (self.account_key(), wallet)
        with ouinex._write_locks_guard:  # short: only the lookup
            lock = ouinex._write_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                ouinex._write_locks[key] = lock
        with lock:
            yield

    def create_order(self, symbol, type, side, amount, price=None, params={}):
        """market or limit order on a perpetual, or on a SPOT market (routed by the type of the market, see create_spot_order_locked).

        params.leverage  mandatory (or set_leverage() for the symbol, or options.defaultLeverage; in that order of precedence), outside the instrument's min/max it is REFUSED (InvalidOrder, nothing is sent). On reduceOnly the
                         leverage of the POSITION is used (the venue rejects a different one: 'Leverage mismatch').
        params.stopLoss / takeProfit  = {'triggerPrice': p}: the stop-loss / take-profit ATTACHED to the position of an ENTRY (market, whole position), triggered by the venue
        params.stopLossPrice / takeProfitPrice  the stop of an OPEN position, on its closing side (both together: the natural OCO): the position's own stop_loss / take_profit
                         (update_open_margin_position), which the platform cancels with the position. Returns a synthetic order, id <position id>:sl | :tp | :sltp, open while
                         set; fetch_order / cancel_order take that id. Refused (nothing sent): no open position, the entry side, a quantity that is not the whole position
                         (NotSupported), a level the market has already reached (checked against the platform's book now), a limit type. With options.legacyAttachedStopLossPrice = True,
                         stopLossPrice / takeProfitPrice are the attached legs instead (legacy).
        params.trailingPercent / trailingAmount (+ trailingTriggerPrice)  the TRAILING PRESET of an open position (closing side, whole position), id <position id>:trail.
                         A standalone trailing stop is refused: the platform does not cancel it with the position.
        params.triggerPrice  a standalone stop order (create_stop_order stop_market, or stop_limit with a limit order): for ENTRIES only (no position, or the same side).
                         On the closing side of an open position, or with reduceOnly, it is InvalidOrder pointing to stopLossPrice / takeProfitPrice: a standalone stop is not
                         cancelled when its position closes and opens a position when it triggers with none; params.icebergAmount, numberOfSlices or placementType an iceberg order (any of the three routes to the iceberg, never to a plain limit order).
        The params of a TWAP, a scaled order or an OTO (frequency, duration, executionStrategy, sliceType, priceTolerancePercent; slicesConfig, distribution, variance, numberOfOrders, priceRangeStart, priceRangeEnd; primaryType, primaryAmount,
                         primaryPrice, secondarySide, secondaryType, secondaryAmount, secondaryPrice) are REFUSED with InvalidOrder naming create_twap_order / create_scaled_order / create_oto_order: create_order does not place them.
        params.allowClosingSide  (or options.allowClosingSide) True: lets a TWAP, iceberg, scaled order or either leg of an OTO through on the CLOSING side of an open position;
                         refused by default (they survive the position, the platform has no reduce-only, they can reverse it); the quantity is capped at the position at creation.
        params.reduceOnly  EMULATED: reads the open position of the instrument; none -> InvalidOrder; same side ->
                         InvalidOrder; the amount is capped at the position (an order larger than the position would FLIP it);
                         then the opposite order is sent and the venue's netting reduces the position.
        params.walletId  wallet that carries the order (id, or MAIN): params.walletId > options.walletId > MAIN. wallet_id is ALWAYS sent.

        Limit orders (type limit + price). There is no client order id and no idempotence: after a
        network cut the order is NEVER sent again; the open and closed orders are read instead (up to options.recoveryTries times), and an order that matches
        (same instrument, side, quantity, created from t0 - 5 s, and only one such) is returned with info.recovered = true,
        otherwise the original error is raised. On a perpetual `timeInForce` other than GTC and `postOnly` true are REFUSED (InvalidOrder, nothing sent); `marginMode`, `clientOrderId` are ignored.

        SPOT: the order carries a client_order_id (params.clientOrderId, generated when absent, returned as order['clientOrderId']);
        params.timeInForce GTC / IOC / FOK / PO (market default FOK, limit default GTC), params.postOnly, params.cost (market: the QUOTE amount
        to spend, quantity_mode quote), params.expiresAt (ms). No leverage, no reduceOnly. params.triggerPrice is a stop order (stop_market /
        stop_limit, stop_price), params.stopLossPrice / takeProfitPrice a conditional order (take-profit / stop-loss / OCO; the platform has disabled them, features.spot says False). After a network cut the order is looked up by its EXACT
        client_order_id (retried), NEVER sent again; if it is not found, the error says the order state is UNKNOWN (a `clientOrderId` does not make
        a spot order unique: never resend a spot order without reading first)."""
        self.load_markets()
        market = self.market(symbol)
        if not market['swap'] and not market['spot']:
            raise NotSupported(self.id + ' create_order() only supports spot and perpetual (swap) markets')
        order_type = type.lower()
        order_side = side.lower()
        if order_type not in ('market', 'limit'):
            raise InvalidOrder(self.id + ' create_order() type must be market or limit, got ' + str(type))
        if order_side not in ('buy', 'sell'):
            raise InvalidOrder(self.id + ' create_order() side must be buy or sell, got ' + str(side))
        if order_type == 'limit' and price is None:
            raise ArgumentsRequired(self.id + ' create_order() limit orders need a price')
        self.refuse_dedicated_params(params)  # TWAP, scaled and OTO params: refused (not ignored), whatever the market
        if market['swap']:
            self.refuse_ignored_swap_params(params)  # timeInForce other than GTC and postOnly: refused (not ignored) on a perpetual
        reduce_only = bool(self.safe_value(params, 'reduceOnly', False))
        if market['spot'] and reduce_only:
            raise InvalidOrder(self.id + ' create_order() reduceOnly is for perpetuals: a spot market has no position')
        wallet = self.resolve_wallet(params)
        if wallet == ALL_WALLETS:
            raise BadRequest(self.id + " create_order() walletId 'all' is for reads: name ONE wallet (its id, or MAIN)")
        if market['spot']:
            with self.write_lock(wallet):  # the same lock as the perpetuals: one (account, wallet) = one order at a time, spot or swap
                return self.create_spot_order_locked(market, order_type, order_side, amount, price, wallet, params, symbol)
        quantity = float(amount)
        if not quantity > 0:
            raise InvalidOrder(self.id + ' create_order() amount must be above 0, got ' + str(amount) + '. Nothing was sent')
        plan = self.swap_order_plan(order_type, params)  # refused here, before the lock and any request, when the params contradict each other
        if reduce_only and plan['route'] == 'margin' and (plan['stop_loss'] is not None or plan['take_profit'] is not None):
            # attached legs are for an ENTRY (check_attached_legs: stop-loss against the closing side, take-profit against the side it fills at); on an order that reduces or closes the position they are refused:
            # their effect there is not defined
            raise InvalidOrder(self.id + ' create_order() params.stopLoss / params.takeProfit are the legs attached to an ENTRY: not on a reduceOnly order (it closes or reduces the position). '
                               'To protect what is left after a partial exit, set the stop of the position (params.stopLossPrice / takeProfitPrice on its closing side). Nothing was sent')
        with self.write_lock(wallet):  # from the reduceOnly position read to the reconciliation after a cut
            if plan['route'] != 'margin':
                return self.create_advanced_locked(plan, market, order_type, order_side, quantity, price, reduce_only, wallet, params, symbol)
            return self.create_order_locked(market, order_type, order_side, quantity, price, reduce_only, wallet, params, symbol, plan)

    def refuse_ignored_swap_params(self, params):
        """every perpetual order is good-till-cancelled and the platform has no post-only: these params are refused, not ignored: an IOC or a post-only
        order would otherwise rest in the book as a plain GTC one. Raised before any request; GTC (any case) and postOnly False are accepted."""
        tif = self.safe_string_upper_2(params, 'timeInForce', 'time_in_force')
        if tif is not None and tif != '' and tif != 'GTC':
            raise InvalidOrder(self.id + ' create_order() timeInForce ' + tif + ' is not available on a perpetual, every perpetual order is GTC. Leave timeInForce out or give GTC. Nothing was sent')
        if self.safe_value(params, 'postOnly', False) is True:
            raise InvalidOrder(self.id + ' create_order() postOnly is not available on a perpetual, the platform has no post-only order there. Leave it out. Nothing was sent')

    def create_order_locked(self, market, order_type, order_side, quantity, price, reduce_only, wallet, params, symbol, plan=None):
        leverage = self.safe_value(params, 'leverage')
        if leverage is None:  # params.leverage > set_leverage (per symbol) > options.defaultLeverage
            leverage = self.stored_leverage(market)
        plan = plan if plan is not None else self.swap_order_plan(order_type, params)
        stop_loss = plan['stop_loss']  # attached to the position: params.stopLoss / takeProfit (and the legacy scalars, see swap_order_plan)
        take_profit = plan['take_profit']
        if leverage is not None:  # refused BEFORE any request, the reduceOnly position read included
            leverage = self.checked_leverage(market, leverage, 'create_order')
        capped_to_position = False
        if reduce_only:
            positions = self.fetch_positions([symbol], {'walletId': wallet})
            capped, position = self.plan_reduce_only(symbol, order_side, quantity, positions)
            capped_to_position = capped < quantity
            quantity = capped
            leverage = position['leverage']
        if leverage is None:
            raise ArgumentsRequired(self.id + ' create_order() needs params.leverage (or set_leverage(), or options.defaultLeverage): the leverage is mandatory on every Ouinex order')
        leverage = int(leverage)
        quantity = float(self.amount_to_precision(symbol, quantity))
        if not quantity > 0:
            raise InvalidOrder(self.id + ' create_order() amount is 0 on the amount grid of ' + symbol + '. Nothing was sent')
        minimum = market['limits']['amount']['min']
        if minimum is not None and quantity < minimum and not reduce_only:
            raise InvalidOrder(self.id + ' create_order() quantity ' + str(quantity) + ' is below the minimum ' + str(minimum) + ' of ' + symbol)
        if not reduce_only:  # an attached leg on the wrong side of the entry is refused before the send: checked here
            try:
                self.check_attached_legs(symbol, order_side, order_type, price, None, stop_loss, take_profit)
            except BaseError as e:
                e.attached_leg_check = True  # refused (or the book unreadable) by the check of the LEGS, before the order was sent: the same entry without them is not affected
                raise
        variables = {'instrument_id': market['id'], 'side': order_side, 'leverage': leverage, 'quantity': quantity,
                     'wallet_id': wallet}
        if stop_loss is not None:
            variables['stop_loss'] = stop_loss
        if take_profit is not None:
            variables['take_profit'] = take_profit
        if order_type == 'limit':
            variables['price'] = float(self.price_to_precision(symbol, price))
        t0 = self.milliseconds()
        try:
            data = self.private_graphql('margin', create_mutation(order_type, order_type == 'limit'), variables, True)
        except RateLimitExceeded:
            raise  # refused before execution: nothing to look for
        except NetworkError as e:
            recovered = self.recover_order(market, order_side, quantity, t0, wallet)  # NEVER a second send
            if recovered is None:
                raise type(e)(str(e) + ' | the order may or may not exist (state UNKNOWN after ' + self.recovery_wording() + '): it is NEVER sent again, read your orders and positions before sending it again')
            recovered['info'] = self.extend(recovered['info'], {'recovered': True})
            self.forget_unknown_margin_currency(wallet)
            return recovered
        created = self.safe_dict(data, 'create_margin_order')
        if created is None:
            raise ExchangeError(self.id + ' create_order() empty answer ' + self.json(data))
        self.forget_unknown_margin_currency(wallet)
        order = self.parse_created_order(created, market, order_type, quantity, price)
        if order_type == 'limit' and order['id'] is not None:
            # the venue lists a RESTING limit order with price null. Remember the price sent so
            # fetch_order / fetch_open_orders can give it back (this process only, bounded: see remember_limit_price).
            self.remember_limit_price(order['id'], variables['price'])
        order['reduceOnly'] = True if reduce_only else None
        if reduce_only:
            order['info'] = self.extend(order['info'], {'capped_to_position': capped_to_position})
        return order

    def recover_order(self, market, side, quantity, t0, wallet=MAIN_WALLET):
        """after a network cut during create_order: has the order reached the venue? Reads, never writes. Only the orders of the wallet.
        The read is repeated (options.recoveryTries x options.recoveryDelay ms) because the venue may create the order after a first read;
        the first exact match ends it, and so does a read that fails (the state stays unknown)."""
        tries = max(1, self.safe_integer(self.options, 'recoveryTries', 3))
        delay = self.safe_integer(self.options, 'recoveryDelay', 4000)
        for attempt in range(0, tries):
            if attempt > 0:
                self.pause(delay)
            readable, order = self.recover_order_read(market, side, quantity, t0, wallet)
            if order is not None:
                return order
            if not readable:
                return None
        return None

    def recover_order_once(self, market, side, quantity, t0, wallet=MAIN_WALLET):
        """one read, the order or None (an unreadable list finds nothing)"""
        return self.recover_order_read(market, side, quantity, t0, wallet)[1]

    def recover_order_read(self, market, side, quantity, t0, wallet):
        """one read: 2 requests, the open list, and the closed list restricted by dateRange to the orders created from t0 - 60 s. -> (readable, order or None)"""
        try:
            rows = self.array_concat(self.order_rows_of(False, wallet), self.order_rows_of(True, wallet, None, t0 - 60000))
        except (NetworkError, ExchangeError):
            return False, None
        row = self.match_recovered_order(rows, market['id'], side, quantity, t0)
        if row is None:
            return True, None
        closed = self.safe_string(row, 'status') in ('completed', 'cancelled', 'rejected', 'partially_filled')
        return True, self.parse_order(row, market, closed)

    def edit_order(self, id, symbol, type, side, amount=None, price=None, params={}):
        """not supported: CCXT's generic version would cancel the order first and then fail to create the new one (the leverage is mandatory), leaving no order.
        Refused before anything is sent, before the write lock; also what edit_order_with_client_order_id reaches."""
        raise NotSupported(self.id + ' edit_order() is not supported: cancel the order, then create a new one (the leverage is mandatory on the new order). Nothing was sent')

    def cancel_order_with_client_order_id(self, clientOrderId, symbol=None, params={}):
        """not supported: orders are cancelled by their id, cancel_order(id). Refused before anything is sent."""
        raise NotSupported(self.id + ' cancel_order_with_client_order_id() is not supported: use cancel_order(id) with the id of the order. Nothing was sent')

    def cancel_order(self, id, symbol=None, params={}):
        """cancel_margin_order(margin_order_id) (the platform answers true). Never cancel_all.
        SPOT (a spot symbol, or params.type = 'spot'): cancel_order(order_id), same way (a spot stop order is a spot order).
        A SYNTHETIC id (<position id>:sl | :tp | :sltp | :trail, returned by create_order for the stop of a position) clears that leg of the position.
        params.trigger = True (or params.stop = True, Freqtrade's flag): cancel_stop_order, or with params.advancedType 'oco' | 'oto' | 'twap' | 'iceberg' |
        'scaled' the matching cancel_<kind>_order; spot: a spot stop order is an ordinary spot order (params.advancedType 'conditional': cancel_conditional_order).
        There is no cancel_all_orders: the platform's cancel-all does not reach stops."""
        self.load_markets()
        spot = self.is_spot_request(symbol, params)
        if not spot and self.parse_synthetic_stop_id(id) is not None:  # the stop of a POSITION: clears that leg (never a margin order)
            return self.cancel_position_stop(id, symbol, params)
        if self.is_trigger_request(params) and not (spot and not self.is_conditional_request(params)):  # a stop (params.advancedType: another advanced object); spot conditional order
            if spot:
                with self.write_lock(self.resolve_wallet(params)):
                    return self.cancel_conditional_order(id, symbol, params)
            return self.cancel_advanced_order(self.advanced_kind_of(params, 'stop'), id, symbol, params)
        with self.write_lock(self.resolve_wallet(params)):
            if spot:
                try:
                    data = self.private_graphql('spot', SPOT_CANCEL_MUTATION, {'i': str(id)}, True)
                except BadRequest as e:
                    if 'selection' not in str(e):  # a validation error stops the request before execution: one retry cannot cancel twice
                        raise
                    data = self.private_graphql('spot', SPOT_CANCEL_WITH_SELECTION, {'i': str(id)}, True)
                if (data or {}).get('cancel_order') is False:
                    raise InvalidOrder(self.id + ' cancel_order() the platform answered false for ' + str(id) + ': read it with fetch_order(' + str(id) + ')')
                return self.safe_order({'id': str(id), 'status': 'canceled', 'symbol': symbol, 'info': data})
            try:
                try:
                    data = self.private_graphql('margin', CANCEL_MUTATION, {'i': str(id)}, True)
                except BadRequest as e:
                    if 'subselection' not in str(e) and 'selection' not in str(e):
                        raise
                    data = self.private_graphql('margin', CANCEL_WITH_SELECTION, {'i': str(id)}, True)
            except OrderNotFound as e:
                raise OrderNotFound(str(e) + self.advanced_id_hint())  # the id may be a stop entry: only params.trigger reaches it
            if (data or {}).get('cancel_margin_order') is False:
                raise InvalidOrder(self.id + ' cancel_order() the platform answered false for ' + str(id) + ': read it with fetch_order(' + str(id) + ')')
        return self.safe_order({'id': str(id), 'status': 'canceled', 'symbol': symbol, 'info': data})

    # ------------------------------------------------------------------ leverage and margin mode (emulated)

    def set_leverage(self, leverage, symbol=None, params={}):
        """EMULATED, no venue call (the venue takes the leverage on every order): stored in options.leverageBySymbol and used by create_order
        when params.leverage is absent. Perpetuals only."""
        self.load_markets()
        return self.emulated_set_leverage(leverage, symbol)

    def fetch_leverage(self, symbol, params={}):
        """EMULATED: the leverage stored by set_leverage (else options.defaultLeverage, else None), cross margin"""
        self.load_markets()
        return self.emulated_fetch_leverage(symbol)

    def set_margin_mode(self, marginMode, symbol=None, params={}):
        """EMULATED: 'cross' is a no-op (the venue margin is cross per wallet); any other mode is NotSupported"""
        return self.emulated_set_margin_mode(marginMode)

    # ------------------------------------------------------------------ trades (emulated)

    def fetch_my_trades(self, symbol=None, since=None, limit=None, params={}):
        """EMULATED for swap and spot: one trade per executed order, info.emulated = true. The price is the order's average price (the price
        the account was charged), the amount the filled quantity, the fee the one on the order as delivered (BASE or QUOTE currency on spot).
        The venue's spot trade list is not used: it lags and carries no fee. Built from the order lists, so on spot it inherits
        their lag (a completed order can show late, some cancelled orders may not show)."""
        self.load_markets()
        orders = self.fetch_orders(symbol, since, None, params)
        trades = []
        for i in range(0, len(orders)):
            trade = self.parse_trade_from_order(orders[i])
            if trade is not None:
                trades.append(trade)
        return trades[-limit:] if limit is not None else trades

    # ------------------------------------------------------------------ SPOT
    #
    # There is NO single spot order query: an order is found through open_orders / closed_orders with their filter arguments. wallet_id is mandatory on
    # those queries and on create_order, so it is always sent (the resolved wallet).

    def is_spot_request(self, symbol, params={}):
        """a spot request: the type of the market when a symbol is given, else params.type, else options.defaultType (swap by default)"""
        if symbol is not None:
            return bool(self.market(symbol)['spot'])
        return self.safe_string(params, 'type', self.safe_string(self.options, 'defaultType', 'swap')) == 'spot'

    def pause(self, ms):
        time.sleep(ms / 1000)

    def spot_order_rows_of(self, closed, wallet, instrument_id=None, client_order_id=None, order_id=None, stop=None):
        """raw spot orders of ONE wallet, filtered by instrument / client_order_id / order_id on the platform's side. The order_id filter
        when the platform refuses the argument (a validation error naming it) the connector remembers it
        (options.spotOrderIdFilter becomes false) and reads the list with `stop` (the caller's exact match) instead. No window is sent: the spot lists give the platform's default
        window (at most options.maxOrderPages x 100 orders, newest first), so a spot order older than that is `not found` here."""
        variables = {'w': wallet}
        if instrument_id is not None:
            variables['i'] = instrument_id
        if client_order_id is not None:
            variables['c'] = client_order_id
        key = 'closed_orders' if closed else 'open_orders'
        max_pages = self.safe_integer(self.options, 'maxOrderPages', 10)
        by_id = order_id is not None and self.safe_bool(self.options, 'spotOrderIdFilter', True)
        if by_id:
            try:
                return self.pages('spot', spot_orders_query(key, True), key, self.extend(variables, {'o': order_id}), max_pages, stop)
            except BadRequest as e:
                if 'order_id' not in str(e):
                    raise
                self.options['spotOrderIdFilter'] = False
        return self.pages('spot', spot_orders_query(key, False), key, variables, max_pages, stop)

    def spot_order_rows(self, closed, params, instrument_id=None, client_order_id=None, stop=None):
        rows = []
        for wallet in self.wallets_to_read(self.resolve_wallet(params)):
            rows = self.array_concat(rows, self.spot_order_rows_of(closed, wallet, instrument_id, client_order_id, None, stop))
        return rows

    def older_than(self, since, time_key):
        """stop() of a paging over a list that comes newest first true once a page holds a row older than `since`"""
        def stop(chunk):
            for i in range(0, len(chunk)):
                created = self.parse8601(self.safe_string(chunk[i], time_key))
                if created is not None and created < since:
                    return True
            return False
        return stop

    def fetch_spot_orders_list(self, closed, symbol, since, limit, params):
        market = self.market(symbol) if symbol is not None else None
        client_order_id = self.safe_string_2(params, 'clientOrderId', 'client_order_id')
        stop = self.older_than(since, 'created_at_iso') if (closed and since is not None) else None
        rows = self.spot_order_rows(closed, params, market['id'] if market is not None else None, client_order_id, stop)
        return self.parse_orders_filtered(rows, closed, symbol, since, limit, True)

    def fetch_spot_order(self, id, symbol, params):
        client_order_id = self.safe_string_2(params, 'clientOrderId', 'client_order_id')
        order_id = str(id) if id is not None and str(id) != '' else None
        if order_id is None and client_order_id is None:
            raise ArgumentsRequired(self.id + ' fetch_order() a spot order needs its id or params.clientOrderId')
        instrument_id = self.market(symbol)['id'] if symbol is not None else None

        def hits(chunk):  # EXACT match on every identifier given, never a prefix
            return [r for r in chunk if (order_id is None or self.safe_string(r, 'order_id') == order_id)
                    and (client_order_id is None or self.safe_string(r, 'client_order_id') == client_order_id)]
        for w in self.wallets_to_read(self.resolve_wallet(params)):
            for closed in (False, True):
                rows = hits(self.spot_order_rows_of(closed, w, instrument_id, client_order_id, order_id, lambda chunk: len(hits(chunk)) > 0))
                if len({self.safe_string(r, 'order_id') for r in rows}) > 1:
                    raise ExchangeError(self.id + ' fetch_order() the client order id ' + str(client_order_id) + ' matches several orders: read them by id')
                if len(rows) > 0:
                    return self.parse_spot_order(rows[0], closed)
        raise OrderNotFound(self.id + ' fetch_order() spot order ' + (order_id or '') + ((' (clientOrderId ' + client_order_id + ')') if client_order_id else '') +
                            ' not found in the open nor the closed orders: a market order can take a few seconds to be listed, retry')

    def fetch_spot_trigger_list(self, group, symbol, since, limit, params):
        """params.trigger on a spot market: the spot STOP orders (type stop_market / stop_limit), which are ordinary spot orders; params.advancedType 'conditional' keeps the
        conditional orders (disabled: creating one is NotSupported)"""
        if self.is_conditional_request(params):
            return self.fetch_conditional_orders_list(group, symbol, since, limit, params)
        by_id = {}
        for closed in ((False, True) if group == 'all' else ((group == 'closed'),)):
            for o in self.fetch_spot_orders_list(closed, symbol, since, None, params):
                if self.safe_string(o['info'], 'type') in ('stop_market', 'stop_limit'):
                    by_id[o['id']] = o
        orders = self.sort_by(list(by_id.values()), 'timestamp')
        return orders[-limit:] if limit is not None else orders

    def create_market_buy_order_with_cost(self, symbol, cost, params={}):
        """SPOT market buy by the amount of QUOTE currency to spend (create_order with quantity_mode quote)"""
        self.load_markets()
        if not self.market(symbol)['spot']:
            raise NotSupported(self.id + ' create_market_buy_order_with_cost() is for spot markets')
        return self.create_order(symbol, 'market', 'buy', cost, None, self.extend(params, {'cost': cost}))

    def create_market_sell_order_with_cost(self, symbol, cost, params={}):
        """not supported: the platform sells a quantity of the base currency, not a quote amount. Refused before anything is sent (CCXT's generic version raises a KeyError)"""
        raise NotSupported(self.id + " create_market_sell_order_with_cost() is not supported: a sell is sized in the base currency. Use create_order(symbol, 'market', 'sell', amount) "
                           "with the amount in base units (cost / price, rounded down to the amount step with amount_to_precision). Nothing was sent")

    def create_spot_order_locked(self, market, order_type, order_side, amount, price, wallet, params, symbol):
        self.spot_unsupported(params)
        trigger = self.safe_number_2(params, 'triggerPrice', 'stopPrice')
        sl = self.safe_number(params, 'stopLossPrice')
        tp = self.safe_number(params, 'takeProfitPrice')
        if sl is not None or tp is not None:  # take-profit / stop-loss / OCO: a conditional order, not an order
            if trigger is not None:
                raise InvalidOrder(self.id + ' create_order() triggerPrice (a stop order) cannot be combined with stopLossPrice / takeProfitPrice (a conditional order)')
            return self.create_spot_conditional_locked(market, order_type, order_side, amount, price, wallet, params, symbol, sl, tp)
        cost = self.safe_string(params, 'cost')
        quantity_mode = 'base'
        if cost is not None:
            if order_type != 'market':
                raise InvalidOrder(self.id + ' create_order() a cost (quote amount) is only for market orders')
            if trigger is not None:
                raise InvalidOrder(self.id + ' create_order() a stop order is sized in the base currency: no cost')
            quantity_mode = 'quote'
            quote_decimals = self.safe_integer(market['info'], 'quote_quantity_decimals')
            if quote_decimals is not None:
                cost = decimal_to_precision(cost, TRUNCATE, quote_decimals, DECIMAL_PLACES)
            quantity = float(cost)
            if not quantity > 0:
                raise InvalidOrder(self.id + ' create_order() cost must be above 0, got ' + str(cost) + '. Nothing was sent')
            minimum_cost = market['limits']['cost']['min']
            if minimum_cost is not None and quantity < minimum_cost:
                raise InvalidOrder(self.id + ' create_order() cost ' + str(quantity) + ' is below the minimum ' + str(minimum_cost) + ' of ' + symbol)
        else:
            quantity = float(self.amount_to_precision(symbol, float(amount)))
            if not quantity > 0:
                raise InvalidOrder(self.id + ' create_order() amount must be above 0 on the amount grid of ' + symbol + ', got ' + str(amount) + '. Nothing was sent')
            minimum = market['limits']['amount']['min']
            if minimum is not None and quantity < minimum:
                raise InvalidOrder(self.id + ' create_order() quantity ' + str(quantity) + ' is below the minimum ' + str(minimum) + ' of ' + symbol)
        tif = self.safe_string_upper_2(params, 'timeInForce', 'time_in_force')
        post_only = bool(self.safe_value(params, 'postOnly', False))
        if tif == 'PO':
            post_only, tif = True, 'GTC'
        if tif is None:  # a stop_market order takes any time in force (the platform asks fok / ioc of a MARKET order only): GTC
            tif = self.safe_string_upper(self.options, 'spotMarketTimeInForce', 'FOK') if (order_type == 'market' and trigger is None) else 'GTC'
        if tif not in ('GTC', 'IOC', 'FOK'):
            raise InvalidOrder(self.id + ' create_order() timeInForce must be GTC, IOC, FOK or PO, got ' + tif)
        client_order_id = self.safe_string_2(params, 'clientOrderId', 'client_order_id') or self.uuid()  # generated: read it back from the order
        if trigger is not None and post_only:
            raise InvalidOrder(self.id + ' create_order() postOnly applies to limit orders only, not to a stop order')
        variables = {'wallet_id': wallet, 'instrument_id': market['id'], 'type': SPOT_STOP_TYPES[order_type] if trigger is not None else order_type,
                     'side': order_side, 'quantity': quantity, 'time_in_force': tif.lower(), 'client_order_id': client_order_id}
        if trigger is not None:
            variables['stop_price'] = float(self.price_to_precision(symbol, trigger))
        if quantity_mode == 'quote':
            variables['quantity_mode'] = 'quote'
        if order_type == 'limit':
            variables['price'] = float(self.price_to_precision(symbol, price))
        if post_only:
            variables['post_only'] = 'on'
        expires_at = self.safe_integer_2(params, 'expiresAt', 'expires_at')
        if expires_at is not None:
            variables['expires_at'] = self.iso8601(expires_at)
        try:
            data = self.private_graphql('spot', SPOT_CREATE_MUTATION, variables, True)
        except RateLimitExceeded:
            raise  # refused before execution: nothing to look for
        except NetworkError as e:
            recovered = self.recover_spot_order(market, client_order_id, wallet)  # NEVER a second send
            if recovered is None:
                tries = max(1, self.safe_integer(self.options, 'spotRecoveryTries', 12))
                delay = self.safe_integer(self.options, 'spotRecoveryDelay', 5000)
                raise type(e)(str(e) + ' | clientOrderId ' + client_order_id + ': order state UNKNOWN after about ' + str(int(tries * delay / 1000)) +
                              ' s; a clientOrderId does not make a spot order unique, so do NOT send it again; look it up later with '
                              "fetch_order('', symbol, {'clientOrderId': '" + client_order_id + "'})")
            recovered['info'] = self.extend(recovered['info'], {'recovered': True})
            return recovered
        created = self.safe_dict(data, 'create_order')
        if created is None:
            raise ExchangeError(self.id + ' create_order() empty answer ' + self.json(data))
        return self.parse_spot_order(created, None, market)

    def recover_spot_order(self, market, client_order_id, wallet):
        """after a network cut during a spot create_order: did the order reach the venue? Reads, never writes. The order is looked up by its
        EXACT client_order_id (open list, then closed list). A just-completed spot market order can appear in the client-id
        lookup late, so the lookup is repeated (options.spotRecoveryTries x options.spotRecoveryDelay ms) before concluding. Two different orders with that id = ambiguous; an unreadable list =
        ambiguous; nothing found = None: the caller raises the ORIGINAL error class with the clientOrderId and a "state UNKNOWN, do not resend"
        message (a `clientOrderId` does not make a spot order unique). Never a resend.
        The per-wallet write lock stays held during these waits on purpose: no other order leaves that wallet while the state of this one
        is unknown."""
        tries = max(1, self.safe_integer(self.options, 'spotRecoveryTries', 12))
        delay = self.safe_integer(self.options, 'spotRecoveryDelay', 5000)
        for attempt in range(0, tries):
            if attempt > 0:
                self.pause(delay)
            try:
                for closed in (False, True):
                    rows = self.spot_order_rows_of(closed, wallet, market['id'], client_order_id, None,
                                                   lambda chunk: self.match_client_order_id(chunk, client_order_id) is not None)
                    exact = [r for r in rows if self.safe_string(r, 'client_order_id') == client_order_id]
                    if len({self.safe_string(r, 'order_id') for r in exact}) > 1:
                        return None
                    if len(exact) == 1:
                        return self.parse_spot_order(exact[0], closed)
            except (NetworkError, ExchangeError):
                return None
        return None

    # ------------------------------------------------------------------ funding

    def fetch_funding_history(self, symbol=None, since=None, limit=None, params={}):
        """margin_funding_fees of the account, mapped position -> instrument through the open AND closed positions, read with
        wallet_id (the venue gives MAIN only without it) for the resolved wallet (walletId 'all' = every wallet, one query each). Default window: 7 days. The window is read in 3-day tiles (options.historyTileDays; a wide window can come back incomplete without an error), both for the funding rows and for the closed positions that give them their symbol; a `since` older than options.maxHistoryDays (400) is clamped to it, with one warning.
        Signed as the trader sees it: negative = paid, positive = received.
        Funding rows are the ONLY source summed here (never the `funding_fee_amount` field of a position). After a PARTIAL reduction the closed part is a separate closed row with a NEW position
        id (it is in closed_margin_positions, so its funding rows map to the instrument) and the remaining open position's `funding_fee_amount` keeps the TOTAL funding since the opening until it
        is fully closed: that field of an open position is never added to the rows of its partial-close rows. A row that appears twice
        (same position id, same timestamp, same amount) is counted once."""
        self.load_markets()
        wallet = self.resolve_wallet(params)
        now = self.milliseconds()
        since = since if since is not None else now - 7 * 86400 * 1000
        market = self.market(symbol) if symbol is not None else None
        pages_cap = self.safe_integer(self.options, 'maxPositionPages', 10)
        funding_key = lambda r: self.safe_string(r, 'margin_position_id', '') + '|' + self.safe_string(r, 'updated_at_iso', '') + '|' + str(self.safe_string(r, 'amount'))
        rows = []
        for w in self.wallets_to_read(wallet):  # without wallet_id the venue returns the funding of MAIN only
            rows = self.array_concat(rows, self.tiled_pages('margin', FUNDING_QUERY, 'margin_funding_fees', {'w': w}, pages_cap, None, since, None, funding_key, 'fetch_funding_history', True))
        if len(rows) == 0:
            return []
        instrument_of = {}
        open_rows = self.open_position_rows(wallet)
        for i in range(0, len(open_rows)):
            instrument_of[self.safe_string(open_rows[i], 'margin_position_id')] = self.safe_string(open_rows[i], 'instrument_id')
        if any(self.safe_string(r, 'margin_position_id') not in instrument_of for r in rows):
            # the closed positions over the SAME tiled window as the funding rows: without a window the platform lists only a default window, and an older funding row would lose its symbol
            for w in self.wallets_to_read(wallet):
                closed_rows = self.tiled_pages('margin', CLOSED_POSITIONS_QUERY, 'closed_margin_positions', {'w': w}, pages_cap, None, since, None, 'margin_position_id', 'fetch_funding_history')
                for i in range(0, len(closed_rows)):
                    instrument_of[self.safe_string(closed_rows[i], 'margin_position_id')] = self.safe_string(closed_rows[i], 'instrument_id')
        result = []
        seen = {}
        for i in range(0, len(rows)):
            row_key = funding_key(rows[i])
            if row_key in seen:
                continue
            seen[row_key] = True
            instrument = instrument_of.get(self.safe_string(rows[i], 'margin_position_id'))
            row_market = self.safe_market_custom(instrument, 'swap') if instrument is not None else None
            if market is not None and (row_market is None or row_market['symbol'] != market['symbol']):
                continue
            entry = self.parse_funding_row(rows[i], row_market['symbol'] if row_market is not None else None, row_market)
            if entry['timestamp'] is not None and entry['timestamp'] < since:
                continue
            result.append(entry)
        result = self.sort_by(result, 'timestamp')
        return result[-limit:] if limit is not None else result

    # ------------------------------------------------------------------ close a position

    def close_position(self, symbol, side=None, params={}):
        """close_margin_position BY ID (never close_all). The id comes from params.positionId (explicit), else from the
        single open position of the instrument IN THE WALLET. Not replayed after a failure. `side` is not used: a wallet holds one position per instrument."""
        self.load_markets()
        with self.write_lock(self.resolve_wallet(params)):
            position_id = self.safe_string(params, 'positionId')
            if position_id is None:
                positions = self.fetch_positions([symbol], params)  # the wallet of params / options (MAIN by default)
                if len(positions) != 1:
                    raise InvalidOrder(self.id + ' close_position() ' + str(len(positions)) + ' open positions on ' + symbol + ': pass params.positionId')
                position_id = positions[0]['id']
            data = self.private_graphql('margin', CLOSE_POSITION_MUTATION, {'p': position_id}, True)
            if (data or {}).get('close_margin_position') is False:
                raise InvalidOrder(self.id + ' close_position() the platform answered false for position ' + position_id + ': read it with fetch_positions()')
        return {'info': data, 'id': position_id, 'symbol': symbol}
