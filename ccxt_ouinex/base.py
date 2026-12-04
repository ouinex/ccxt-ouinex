# -*- coding: utf-8 -*-
"""Pure (I/O free) part of the Ouinex connector, shared by the sync and the async classes.

Everything here builds a request or parses a response; nothing awaits or blocks. The
sync class (`ouinex.py`) and the async class (`async_support/ouinex.py`) only add the
transport (`request`, websocket) around these building blocks.
"""

import email.utils
import logging
import math
import re
import ssl

from ccxt.base.errors import (
    ArgumentsRequired, AuthenticationError, BadRequest, BadSymbol, BaseError, NetworkError, NotSupported, ExchangeError, ExchangeNotAvailable, InsufficientFunds, OperationRejected,
    InvalidOrder, MarketClosed, OrderNotFillable, OrderNotFound, PermissionDenied, RateLimitExceeded, RequestTimeout,
)
from ccxt.base.decimal_to_precision import TICK_SIZE


try:  # the HTTP libraries of the sync and the async CCXT classes: only their exception types are needed here
    import requests.exceptions as requests_errors
except ImportError:  # pragma: no cover
    requests_errors = None
try:
    import aiohttp
except ImportError:  # pragma: no cover
    aiohttp = None


logger = logging.getLogger(__name__)
SETTLE_FALLBACK_WARNED = set()  # routes already warned about, once per process

# Trading fee per product class (rate of the notional, level 0): the grid comes from the public fees page. Some classes carry no commission
# (spread only). The fee depends on the account's fee group and level (`tierBased`): the constants below are the base rates.
SWAP_FEE_BY_CLASS = {'perpetual': 0.00045, 'stocks': 0.003, 'indexes': 0.0, 'forex': 0.0, 'commodities': 0.0, 'metals': 0.0}
SPOT_FEE = 0.00156


class TokenRefused(AuthenticationError):
    """the venue condemned the session token (HTTP 200 + AUTH_TOKEN_NOT_AUTHORIZED, or HTTP 401). The key itself may be fine:
    the sync class signs in again (see `OuinexPrivate.private_graphql`)."""
    pass


MASK = '***'
# generic shapes, applied on top of the exact values (key, secret, every session token this instance ever held)
BEARER_PATTERN = re.compile(r'(Bearer\s+)[^\s"\',}\]\\]+', re.IGNORECASE)  # a backslash ends the run: in escaped JSON it is the escape of the closing quote
JWT_FIELD_PATTERN = re.compile(r'(["\']jwt["\']\s*:\s*["\'])[^"\']*(["\'])')
JWT_SHAPE_PATTERN = re.compile(r'eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*')
SIGNIN_VARIABLE_PATTERN = re.compile(r'(["\'](?:k|s)["\']\s*:\s*["\'])[^"\']*(["\'])')
# Errors that say how to fix them: the message STARTS with the fix in plain words, then keeps the platform's own text. The exception CLASS is unchanged
# (it comes from the `exceptions` table below). First match wins; `{0}` is the first group of the pattern when it has one.
IP_REFUSED_PATTERN = re.compile(r'\bIP\b[^"]{0,60}(?:not allowed|allow-?list|whitelist|restrict|blocked|denied)|(?:whitelist|allow-?list)[^"]{0,40}\bIP\b|IP_NOT_ALLOWED|IP_RESTRICT', re.IGNORECASE)
KEY_REFUSED_PATTERN = re.compile(r'INVALID_API_KEY|INVALID_CREDENTIALS|API key[^"]{0,40}(?:expired|invalid|disabled|revoked)|(?:key|token)[^"]{0,40}expired|expired[^"]{0,20}(?:key|token)', re.IGNORECASE)
DOCTOR = "run 'python -m ccxt_ouinex doctor' to see what is wrong"
ERROR_HINTS = (
    (re.compile(r'PERMS_GUARD_\w+\s+([A-Za-z_]+)'),
     "your API key lacks the permission '{0}': tick it in the API key settings of your Ouinex account, or create a new key with it (" + DOCTOR + ")."),
    (IP_REFUSED_PATTERN,
     "the platform refuses requests from this IP address: add the public address of this machine to the IP allow-list of the API key (Ouinex account settings; a key holds 1 to 3 addresses)."),
    (KEY_REFUSED_PATTERN,
     "the platform refused this API key (wrong, disabled or expired): check the key and the secret, its expiry date, and that it belongs to this platform (a demo key does not work on the live platform, and the opposite). Create a new key if needed (" + DOCTOR + ")."),
    (re.compile(r'Forbidden resource|FORBIDDEN|PERMS_GUARD'),
     "your API key may not do this: a permission is missing on the key. Tick it in the API key settings of your Ouinex account, or create a new key with it (" + DOCTOR + ")."),
    (re.compile(r'Quantity must be a multiple of'),
     "the amount is not a multiple of the market's step: round it with exchange.amount_to_precision(symbol, amount)."),
    (re.compile(r'quantity is too small|QUANTITY_MUST_BE_GREATER_THAN_MIN|MIN_QUANTITY'),
     "the amount is below the market's minimum: send at least market['limits']['amount']['min'] and round it with exchange.amount_to_precision(symbol, amount)."),
    (re.compile(r'Not enough margin|MARGIN_TRANSACTION_INSUFFICIENT_BALANCE|INSUFFICIENT_BALANCE'),
     "the wallet does not have enough free margin for this order: lower the amount or the leverage, or add funds to this wallet. If the wallet is funded, the order went to the wrong wallet: check walletId (" + DOCTOR + ")."),
    (re.compile(r'Trading is disabled for|MARKET_CLOSED|market is closed'),
     "this market is closed or trading is disabled on it: wait for its session to open (CFD markets have hours, crypto perpetuals do not) or trade another market."),
    (re.compile(r'PRICE_TOO_CLOSE_TO_MARKET|(?:Stop loss|Take profit) \([^)]*\) must be at (?:most|least) \S+ \((?:bid|ask) [-+] \d+ tick\(s\)\)'),
     "the price, stop loss or take profit is too close to the market: this market requires a minimum distance from the market; the platform's answer gives that distance, and for a stop loss or take profit the closest level allowed ('boundary'). "
     "The platform refused it: no order was placed, and a refused change leaves the position's stop loss and take profit as they were. Move the level further away and send again."),
    (re.compile(r'GQL_ERR\.THROTTLE|SOFT_LOCK'),
     "too many requests: the platform protects itself against bursts. Slow down, keep enableRateLimit on, do not set rateLimit much below 250 ms, ask for fewer symbols, and try again in a minute."),
)
RATE_LIMIT_HINT = ERROR_HINTS[-1][1]
SESSION_REFUSED_HINT = ("the platform refused the session (HTTP 401): the connector signs in again by itself; if it persists, check the key, its expiry date and the IP "
                        "allow-list (" + DOCTOR + "). After a refused write, read your orders and positions before sending it again.")

LAST_ATTRIBUTES = ('last_request_body', 'last_request_headers', 'last_http_response', 'last_json_response', 'last_response_headers')


class RedactingLogger(object):
    """wraps the logger of ONE connector instance (never the shared `ccxt.base.exchange` logger): CCXT's `fetch` calls
    `logger.debug("%s %s, Request: %s %s", ...)` even without `verbose`, and Freqtrade -vvv turns that logger on. The message and every
    format argument are redacted, then forwarded to the real logger."""

    def __init__(self, logger, redact):
        self._logger = logger
        self._redact = redact

    def _clean(self, value):
        return value if isinstance(value, (int, float, bool)) or value is None else self._redact(value)

    def _forward(self, name, msg, args, kwargs):
        getattr(self._logger, name)(self._clean(msg), *[self._clean(a) for a in args], **kwargs)

    def debug(self, msg, *args, **kwargs):
        self._forward('debug', msg, args, kwargs)

    def info(self, msg, *args, **kwargs):
        self._forward('info', msg, args, kwargs)

    def warning(self, msg, *args, **kwargs):
        self._forward('warning', msg, args, kwargs)

    def error(self, msg, *args, **kwargs):
        self._forward('error', msg, args, kwargs)

    def exception(self, msg, *args, **kwargs):
        self._forward('exception', msg, args, kwargs)

    def critical(self, msg, *args, **kwargs):
        self._forward('critical', msg, args, kwargs)

    def log(self, level, msg, *args, **kwargs):
        self._logger.log(level, self._clean(msg), *[self._clean(a) for a in args], **kwargs)

    def __getattr__(self, name):
        return getattr(self._logger, name)


class OuinexBase(object):
    """mixin: put it BEFORE the ccxt Exchange class in the bases (`class ouinex(OuinexBase, Exchange)`)"""

    # ------------------------------------------------------------------ secrets
    #
    # The sign-in sends the key and the secret in the GraphQL variables (the platform imposes it), and every later request carries
    # the session token in its Authorization header. CCXT prints requests and responses when `verbose` is on and keeps copies in
    # `last_*`: both go through the redaction below.

    # the session token is NOT an option (options are printed, copied, serialised): a private attribute, class-level default
    _ouinex_jwt = None
    _ouinex_jwt_scope = None   # (hosts, key) the token was obtained for: a token is only ever sent where, and for the key, it was issued
    _ouinex_seen_tokens = ()

    def __init__(self, config={}):
        super(OuinexBase, self).__init__(config)
        self.logger = RedactingLogger(self.logger, self.redact)  # covers logger.debug in CCXT's fetch, sync and async

    def token_scope(self):
        return (self.json(self.urls.get('api')), self.apiKey)

    def remember_token(self, token):
        self._ouinex_jwt = token
        self._ouinex_jwt_scope = self.token_scope() if token is not None else None
        if token is not None and token not in self._ouinex_seen_tokens:
            self._ouinex_seen_tokens = (tuple(self._ouinex_seen_tokens) + (token,))[-16:]  # an older token has expired, and a JWT-shaped string is masked anyway by JWT_SHAPE_PATTERN

    def cut_while_reading(self, error):
        """a NetworkError replacing `error` when the connection broke while the BODY of an answer was being read, else None. CCXT turns only some of these
        into a NetworkError (requests: a ChunkedEncodingError is one only when its text says 'Connection broken'; aiohttp: a ClientPayloadError becomes a plain
        ExchangeError). That conversion has to happen before the caller decides what to do: after a cut the order recovery reads the lists and NEVER resends,
        whereas an ExchangeError is read as a refusal. A status refusal (HTTPError), a TLS failure and every error that CCXT classified already stay as they are."""
        if isinstance(error, NetworkError):
            return None
        if isinstance(error, BaseError) and type(error) is not ExchangeError:
            return None
        causes = []
        seen = set()
        cause = error if not isinstance(error, BaseError) else error.__cause__
        while cause is not None and id(cause) not in seen:
            seen.add(id(cause))
            causes.append(cause)
            cause = cause.__cause__
        body_cuts = ()
        if requests_errors is not None:
            body_cuts += (requests_errors.ChunkedEncodingError, requests_errors.ContentDecodingError)
        if aiohttp is not None:
            body_cuts += (aiohttp.ClientPayloadError,)
        for cause in causes:
            if isinstance(cause, ssl.SSLError):
                return None
            if body_cuts and isinstance(cause, body_cuts):
                return NetworkError(str(error) if isinstance(error, BaseError) else self.id + ' ' + type(error).__name__ + ' while reading the answer')
        if not isinstance(error, BaseError) and isinstance(error, (ConnectionError, EOFError)):  # a raw reset that CCXT's transport did not wrap
            return NetworkError(self.id + ' ' + type(error).__name__ + ' while reading the answer')
        return None

    def secret_values(self):
        values = [self.apiKey, self.secret] + list(self._ouinex_seen_tokens)
        return sorted({v for v in values if isinstance(v, str) and v != ''}, key=len, reverse=True)

    def redact(self, text):
        """text with the key, the secret, the session tokens and the usual token shapes replaced by ***"""
        text = str(text)
        for value in self.secret_values():
            text = text.replace(value, MASK)
            text = text.replace(self.json(value)[1:-1], MASK)  # the JSON-escaped form
        if 'service_signin' in text:
            text = SIGNIN_VARIABLE_PATTERN.sub(lambda m: m.group(1) + MASK + m.group(2), text)
        text = BEARER_PATTERN.sub(lambda m: m.group(1) + MASK, text)
        text = JWT_FIELD_PATTERN.sub(lambda m: m.group(1) + MASK + m.group(2), text)
        return JWT_SHAPE_PATTERN.sub(MASK, text)

    def redact_object(self, value):
        """copy of a str / dict / list with every string redacted"""
        if isinstance(value, str):
            return self.redact(value)
        if isinstance(value, dict) or hasattr(value, 'items'):
            return {self.redact(k) if isinstance(k, str) else k: self.redact_object(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.redact_object(v) for v in value]
        return value

    def log(self, *args):
        print(*[self.redact(a) for a in args])

    def scrub_last(self):
        """CCXT keeps the last request and response on the instance: after a request that carried (or returned) a secret, mask them"""
        for name in LAST_ATTRIBUTES:
            value = getattr(self, name, None)
            if value is not None:
                setattr(self, name, self.redact_object(value))
        cache = getattr(self, 'fetchHistoryCache', None)
        if cache:  # only when the user enabled fetchHistoryCacheSize
            for entry in cache:
                if isinstance(entry, dict):
                    for key in ('request', 'response'):
                        if key in entry:
                            entry[key] = self.redact_object(entry[key])
                    if isinstance(entry.get('error'), BaseException):
                        self.redact_error(entry['error'])

    def redact_error(self, error):
        """mask the secrets inside an exception, IN PLACE (same object, same class, same structure, only the message changes), and in
        the exceptions chained to it. CCXT builds some messages from the raw HTTP body (an HTML error page, plain-text 4xx / 5xx)
        or from the request: whatever path raised, the text that leaves this connector is clean."""
        seen = set()
        while error is not None and id(error) not in seen:
            seen.add(id(error))
            try:
                error.args = tuple(self.redact(a) if isinstance(a, str) else a for a in error.args)
            except Exception:  # an exception that refuses new args keeps its text: never mask the original failure
                pass
            error = error.__cause__ or error.__context__
        return error

    def describe(self):
        return self.deep_extend(super(OuinexBase, self).describe(), {
            'id': 'ouinex',
            'name': 'Ouinex',
            'countries': [],
            'version': 'v4',
            'rateLimit': 250,  # ms between requests: 4 a second at most (the connector's own pace, not a platform limit); override with ccxt.ouinex({'rateLimit': ...})
            'pro': False,
            'certified': False,
            'has': {
                'CORS': None,
                'spot': True,
                'margin': False,
                'swap': True,
                'future': False,
                'option': False,
                'fetchMarkets': True,
                'fetchCurrencies': True,
                'fetchCurrenciesWs': False,  # CCXT's base class says 'emulated' for every Ws flag; this connector has no websocket class and no fetch_currencies_ws
                'fetchTicker': True,
                'fetchTickers': True,
                'fetchOHLCV': True,
                'fetchOrderBook': True,  # emulated: one-shot GraphQL websocket subscription
                'fetchTrades': False,
                # funding data is public (margin_instruments.funding_data) but its sign and interval
                # are not documented: raw values are exposed in market['info']['funding_data'] only
                'fetchFundingRate': False,
                'fetchFundingRates': False,
                'fetchFundingRateHistory': False,
                'fetchTime': True,  # HTTP Date header of a light public query: second resolution (no public field gives the time)
                'fetchStatus': True,  # a light public query answers: ok / maintenance / error
                # private API: not implemented yet
                'createOrder': False,
                'cancelOrder': False,
                'cancelAllOrders': False,
                'editOrder': False,
                'fetchOrder': False,
                'fetchOrders': False,
                'fetchOpenOrders': False,
                'fetchClosedOrders': False,
                'fetchMyTrades': False,
                'fetchBalance': False,
                'fetchPosition': False,
                'fetchPositions': False,
                'fetchLedger': False,
                'fetchDeposits': False,
                'fetchWithdrawals': False,
                'fetchDepositAddress': False,
                'withdraw': False,
                'setLeverage': False,
                'setMarginMode': False,
            },
            'urls': {
                'logo': None,
                'api': {
                    'spot': 'https://live-api.ouinex.com',
                    'margin': 'https://live-margin-api.ouinex.com',
                },
                'test': {
                    'spot': 'https://demo-api.ouinex.com',
                    'margin': 'https://demo-margin-api.ouinex.com',
                },
                'doc': 'https://api.ouinex.com',
            },
            'api': {
                'spot': {'post': {'graphql': 1}},
                'margin': {'post': {'graphql': 1}},
            },
            'requiredCredentials': {  # public data needs none: they are only checked when a private call has to sign in
                'apiKey': True,
                'secret': True,
            },
            'fees': {  # base rates, see SWAP_FEE_BY_CLASS: the market's own maker / taker is the rate of its class
                'trading': {'tierBased': True, 'percentage': True, 'maker': SWAP_FEE_BY_CLASS['perpetual'], 'taker': SWAP_FEE_BY_CLASS['perpetual']},
                'swap': {'trading': {'tierBased': True, 'percentage': True, 'maker': SWAP_FEE_BY_CLASS['perpetual'], 'taker': SWAP_FEE_BY_CLASS['perpetual']}},
                'spot': {'trading': {'tierBased': True, 'percentage': True, 'maker': SPOT_FEE, 'taker': SPOT_FEE}},
            },
            'precisionMode': TICK_SIZE,
            # values of the periodicity enum the platform accepts.
            # 'minute1', 'hour2' and 'hour12' do NOT exist.
            'timeframes': {
                '1m': 'minute',
                '5m': 'minute5',
                '10m': 'minute10',
                '15m': 'minute15',
                '30m': 'minute30',
                '1h': 'hour',
                '4h': 'hour4',
                '8h': 'hour8',
                '1d': 'day',
                '1w': 'week',
                '1M': 'month',
            },
            'options': {
                'defaultType': 'swap',
                'fetchOHLCVMaxLimit': 10000,  # bars per call: 10000 stays well under CCXT's default timeout; above ~30000 raise `timeout` too
                'fetchOHLCVDefaultLimit': 100,  # no date_range -> 100 bars
                # volume is not provided by default: None (volume column = None).
                # 'nan' = float('nan'), 0 (or '0' / 'zero') = 0.0, for tools that cast the volume with float();
                # 'volume_from' / 'volume_to' (older option) expose the raw field instead.
                'ohlcvVolume': None,
                'settleRateTtl': 60,  # seconds: cache of fetch_quote_to_settle_rate, per (quote, settle) currency pair
                'settleRateMaxAgeHours': 72,  # no bid/ask on the FX route (weekend): the close of its last 1h candle is used if not older than this
                'tickerLast': None,  # None: `last` stays None (no public trade tape). 'mid': last and close = (bid + ask) / 2 when both exist
                'leverageBySymbol': {},  # set_leverage (EMULATED): unified symbol -> leverage, used by create_order when params.leverage is absent
                'wsTimeout': 10000,  # ms, fetch_order_book
                'walletId': None,  # optional: omitted from every request while None
                'limitPrices': {},  # order id -> price sent: the venue lists a resting limit order with price null
                'limitPricesMax': 1000,  # bound of that cache (an entry also leaves once its order is no longer open)
                'defaultLeverage': None,  # create_order: used when params.leverage is absent; no default = ArgumentsRequired
                'maxOrderPages': 10,  # pages of 100 read when listing orders (open, then closed)
                'marginOrderLookup': True,  # fetch_order through margin_order (1 request); set to False by itself if the key lacks that permission
                'spotMarketTimeInForce': 'fok',  # spot: time_in_force is mandatory; market orders default to this (fok), limit orders to gtc
                'spotOrderIdFilter': True,  # spot fetch_order by id sends the order_id filter argument; set to False by itself if the platform refuses it
                'spotRecoveryTries': 12,  # spot reconciliation after a network cut: lookups by client_order_id ...
                'spotRecoveryDelay': 5000,  # ... ms apart (the spot lists can lag behind a fill)
                'maxWindowOrderPages': 100,  # safety cap of the pages read inside a `since` window of the closed orders (the 1 000-order bound does not apply there)
                'maxPositionPages': 10,
                'historyTileDays': 3,  # width of the time windows a history read is cut into (a wide window can come back incomplete without an error)
                'historyCacheMinutes': 60,  # funding rows of a tile that ended more than this many minutes ago are kept in process (never orders or positions)
                'maxHistoryDays': 400,  # a `since` older than now minus this is clamped to it (one warning per process and method)
                'recoveryTries': 3,  # perpetual reconciliation after a network cut: reads of the venue's lists ...
                'recoveryDelay': 4000,  # ... ms apart (none before the first); never a second send
                'recoveryWindow': 5000,  # ms before t0: orders created from t0 - 5 s count as candidates after a network cut
                'sandboxFees': 'zero',  # on the demo hosts the markets' maker / taker are 0 ('live' keeps the live rates); live mode is never affected
                'takerFee': None,  # None: every market has the rate of its class (see SWAP_FEE_BY_CLASS); a number overrides ALL markets
                'makerFee': None,
                'legacyAttachedStopLossPrice': False,  # True: a scalar stopLossPrice / takeProfitPrice means a leg attached to the position of an entry (legacy; will be removed)
                'maxRetriesOnFailure': 0,  # CCXT transport retries: never raise it, a mutation is NEVER replayed
            },
            'exceptions': {
                # platform codes and messages, matched as substrings of the error text
                'exact': {
                    'GQL_ERR.THROTTLE.SOFT_LOCK': RateLimitExceeded,
                    'GQL_ERR.THROTTLE.RATE_LIMIT_EXCEEDED': RateLimitExceeded,  # dated order reads can be throttled
                    'AUTH_GUARD_NO_JWT_FOUND_IN_HEADERS': AuthenticationError,
                    'AUTH_TOKEN_NOT_AUTHORIZED': TokenRefused,  # session token condemned: sign in again, do not replay
                    'AUTH_GUARD_JWT_TOKEN_NOT_AUTHORIZED': TokenRefused,
                    'GRAPHQL_VALIDATION_FAILED': BadRequest,
                    'FORBIDDEN': PermissionDenied,
                    'INVALID_API_KEY': AuthenticationError,
                    'INVALID_CREDENTIALS': AuthenticationError,
                    'QUANTITY_MUST_BE_GREATER_THAN_MIN': InvalidOrder,
                    'MIN_QUANTITY': InvalidOrder,
                    'LEVERAGE_MIN': InvalidOrder,
                    'INVALID_PARAMS': BadRequest,
                    'INVALID_INPUT': BadRequest,
                },
                'broad': {
                    # order refusals:
                    'Trading is disabled for': MarketClosed,
                    'Failed to delete open margin orders': ExchangeNotAvailable,  # transient, platform side
                    # unknown ids in cancel_margin_order and close_margin_position
                    'Failed to find open margin order': OrderNotFound,
                    'Margin position not found': OrderNotFound,
                    'GQL_ERR.THROTTLE.SOFT_LOCK': RateLimitExceeded,
                    'AUTH_GUARD_NO_JWT_FOUND_IN_HEADERS': AuthenticationError,
                    'AUTH_GUARD_JWT_TOKEN_NOT_AUTHORIZED': TokenRefused,
                    'AUTH_TOKEN_NOT_AUTHORIZED': TokenRefused,
                    'Forbidden resource': PermissionDenied,
                    'PERMS_GUARD_RESTRICT_ABSENT': PermissionDenied,  # a key without the permission may not read `wallets`
                    'GRAPHQL_VALIDATION_FAILED': BadRequest,
                    'Not enough margin': InsufficientFunds,  # 'Not enough margin to proceed with the order: available X < required Y'
                    'MARGIN_TRANSACTION_INSUFFICIENT_BALANCE': InsufficientFunds,
                    'INSUFFICIENT_BALANCE': InsufficientFunds,
                    'Not enough liquidity': OrderNotFillable,  # market order refused: no depth for the quantity
                    "Couldn't get an average price": OrderNotFillable,
                    'Could not find ask or bid': OrderNotFillable,  # no quote: market closed or no feed
                    'Oracle price not found': ExchangeNotAvailable,  # no conversion rate for the quote currency
                    'quantity is too small': InvalidOrder,  # "Couldn't get quote for GER40 - quantity is too small"
                    'Quantity must be a multiple of': InvalidOrder,
                    'QUANTITY_MUST_BE_GREATER_THAN_MIN': InvalidOrder,
                    'MIN_QUANTITY': InvalidOrder,
                    'Leverage mismatch': InvalidOrder,  # the leverage of an order must equal the one of the open position
                    'Leverage cannot be changed': InvalidOrder,
                    'LEVERAGE_MIN': InvalidOrder,
                    'Stop loss (': InvalidOrder,  # "Stop loss (X) must be greater than Y (ask)"
                    'Take profit (': InvalidOrder,  # same shape
                    # a stop / take profit refused (update_open_margin_position, create_margin_order): on the wrong side of the book ('Stop loss cannot be below ask price'), or closer to the market than
                    # the minimum distance of the instrument: 'Stop loss (X) must be at most B (bid - N tick(s))', 'Take profit (X) must be at least B (ask + N tick(s))'. create_margin_order: the WHOLE order is
                    # refused (no position opens); update_open_margin_position: the previous level stays
                    'STOP_LOSS_OUT_OF_BOUNDS': InvalidOrder,      # both forms above
                    'TAKE_PROFIT_OUT_OF_BOUNDS': InvalidOrder,    # 'Take profit (X) must be at least B (ask + N tick(s))'
                    'PRICE_TOO_CLOSE_TO_MARKET': InvalidOrder,    # a limit price closer to the market than the minimum distance of the instrument: nothing is executed
                    'Stop loss cannot be': InvalidOrder,
                    'Take profit cannot be': InvalidOrder,
                    'API_KEY_ERROR': AuthenticationError,  # sign-in refused: "API_KEY_ERROR: INVALID_SECRET (...)"
                    'GQL_ERR.THROTTLE.': RateLimitExceeded,  # the family: RATE_LIMIT_EXCEEDED, SOFT_LOCK
                    'MAX_LEVERAGE_FOR_INSTRUMENT': InvalidOrder,  # leverage above the instrument's maximum: the order is refused, nothing was executed
                    'ORDER_TYPE_DISABLED': NotSupported,  # GQL_ERR.OTO_ORDER.ORDER_TYPE_DISABLED "OTO orders are currently disabled": disabled
                    'Failed to find oto margin order': OrderNotFound,  # an OTO id the platform does not know
                    'Failed to find stop margin order': OrderNotFound,  # a stop id the platform does not know
                    'Failed to find iceberg margin order': OrderNotFound,  # an iceberg id the platform does not know
                    'Failed to find twap margin order': OrderNotFound,  # a TWAP id the platform does not know
                    'Failed to find scaled margin order': OrderNotFound,  # a scaled-order id the platform does not know
                    'Failed to find oco margin order': OrderNotFound,  # an OCO id the platform does not know (never the broad 'Failed to find')
                    'OCO order is already cancelled': OrderNotFound,  # a second cancel of an OCO
                    'Failed to find open margin position': OrderNotFound,  # update_open_margin_position / close_margin_position on a position that is no longer open
                    # advanced orders (validation errors: nothing executed). The code carries the family:
                    'GQL_ERR.STOP_ORDER.': InvalidOrder,      # TRIGGER_PRICE_REQUIRED, LIMIT_PRICE_REQUIRED, INVALID_CALLBACK_RATE (0.01-50 %), ALREADY_FINISHED (cancel of a finished stop)
                    'GQL_ERR.TWAP.': InvalidOrder,            # SLICE_TOO_SMALL, INVALID_FREQUENCY_DURATION (duration 5-1440 MINUTES, at least 2 slices)
                    'GQL_ERR.SCALED_ORDER.': InvalidOrder,    # INVALID_PRICE_RANGE (start must be LESS than end, whatever the side), TOTAL_QUANTITY_TOO_SMALL
                    'GQL_ERR.STOP_PRESET.': InvalidOrder,     # ALREADY_FINISHED
                    'GQL_ERR.TRAILING_PRESET.': InvalidOrder,  # CONFLICTS_WITH_STOP (a stop preset is active: cancel it first)
                    'CONDITIONAL_ORDERS_DISABLED': NotSupported,  # spot conditional orders are disabled
                    'MARKET_CLOSED': MarketClosed,  # market closed
                    'market is closed': MarketClosed,  # market closed
                    'Margin order not found': OrderNotFound,  # margin_order with an unknown id: "Margin order not found <id>"
                    'FIND_ORDER_FAILED': OrderNotFound,
                    'ORDER_NOT_FOUND': OrderNotFound,
                    'RPC_CLIENT_TIMEOUT': RequestTimeout,  # the platform timed out: the order may or may not exist
                    'stuck in requested status': ExchangeNotAvailable,
                    'INVALID_PARAMS': BadRequest,
                    'INVALID_INPUT': BadRequest,
                },
            },
        })

    # ------------------------------------------------------------------ transport (pure part)

    def sign(self, path, api=['public'], method='GET', params={}, headers=None, body=None):
        # headers / body: some CCXT 4.5 versions pass them (always None from request()), others do not: both shapes are accepted, neither is used
        section = api[0] if isinstance(api, list) else api  # 'spot' or 'margin'
        url = self.urls['api'][section] + '/' + path
        headers = {'Content-Type': 'application/json'}
        token = self.safe_string(params, '_token')  # private calls only; public ones never carry the session token
        if token is not None:
            headers['Authorization'] = 'Bearer ' + token
        body = self.json(self.omit(params, '_token'))
        return {'url': url, 'method': 'POST', 'body': body, 'headers': headers}

    def graphql_payload(self, api, query, variables=None, token=None, no_retry=False):
        if api not in ('spot', 'margin'):
            raise BadRequest(self.id + ' graphql_request() api must be spot or margin')
        request = {'query': query, 'variables': variables if variables is not None else {}}
        if token is not None:
            request['_token'] = token  # removed by sign(): it travels as the Authorization header, never in the body
        if no_retry:
            request['maxRetriesOnFailure'] = 0  # read and removed by CCXT's fetch2: a mutation is never replayed by the transport
        return request

    def graphql_data(self, response):
        data = self.safe_dict(response, 'data')
        if data is None:
            raise ExchangeError(self.redact(self.id + ' empty GraphQL response ' + self.json(response)))
        return data

    def time_from_headers(self, headers):
        """server time in ms from the HTTP `Date` header (RFC 7231): SECOND resolution, truncated. No public field of the API gives the time."""
        value = None
        for key in (headers or {}):
            if str(key).lower() == 'date':
                value = headers[key]
                break
        if value is None:
            raise ExchangeError(self.id + ' fetch_time() the answer carries no Date header')
        try:
            return int(email.utils.parsedate_to_datetime(str(value)).timestamp() * 1000)
        except (TypeError, ValueError):
            raise ExchangeError(self.id + ' fetch_time() unreadable Date header ' + str(value))

    def status_from_error(self, e):
        """CCXT status structure of a failed light query: HTTP 5xx (ExchangeNotAvailable) = maintenance, anything else = error"""
        status = 'maintenance' if isinstance(e, ExchangeNotAvailable) else 'error'
        return {'status': status, 'updated': self.milliseconds(), 'eta': None, 'url': None, 'info': e.__class__.__name__ + ': ' + str(e)}

    def handle_errors(self, code, reason, url, method, headers, body, response, requestHeaders, requestBody):
        # GraphQL answers HTTP 200 with an 'errors' array (and HTTP 400 for validation errors)
        if code == 401:
            raise TokenRefused(self.redact(self.id + ' ' + SESSION_REFUSED_HINT + ' Platform answer: HTTP 401 ' + str(reason)))
        if response is None:
            if code is not None and code >= 500:
                raise ExchangeNotAvailable(self.id + ' HTTP ' + str(code) + ' ' + str(reason))
            return None
        errors = self.safe_list(response, 'errors')
        if not errors:  # absent, null or an EMPTY list: an answer without errors
            return None
        try:
            self.raise_graphql_errors(errors)
        except BaseError as e:
            # a GraphQL answer can carry data AND errors (a nested field that failed after its root resolved): that request WAS processed, whatever the error says. A caller
            # that reads a refusal as "nothing was executed" (the Freqtrade adapter, before it sets a cleared stop again after a refused exit) checks this flag first
            data = self.safe_dict(response, 'data')
            e.answered_with_data = data is not None and any(value is not None for value in data.values())
            raise

    def fix_hint(self, text):
        """the plain-words fix for the platform text `text` (None when nothing known matches). Built from the permission name or the fixed sentences of
        ERROR_HINTS only; the caller redacts the whole message anyway."""
        for pattern, template in ERROR_HINTS:
            found = pattern.search(text)
            if found:
                return template.format(found.group(1) if pattern.groups else '')
        return None

    def with_fix(self, platform_text):
        """`ouinex <fix> Platform answer: <text>` when a fix is known, the text unchanged otherwise. The secrets are masked in the whole"""
        hint = self.fix_hint(platform_text)
        if hint is None:
            return platform_text
        return self.redact(self.id + ' ' + hint + ' Platform answer: ' + platform_text)

    def raise_graphql_errors(self, errors):
        feedback = self.with_fix(self.redact(self.id + ' ' + self.json(errors)))
        # two messages the platform returns when two requests on the same wallet collide
        if 'Deadlock found' in feedback:  # a refusal: the request was turned away
            raise OperationRejected(self.id + ' the platform rejected this request because another request on the same wallet was in progress. '
                                    'Read your open orders and positions, then send it again if it is not there.')
        if 'Lock wait timeout exceeded' in feedback:  # the outcome is not known: handled as a network cut (a NetworkError), never as a refusal
            raise RequestTimeout(self.id + ' the platform did not finish this request because another request on the same wallet was in progress: '
                                 'the outcome is unknown. Read your open orders and positions before sending it again.')
        for i in range(0, len(errors)):
            error = errors[i] if isinstance(errors[i], dict) else {}
            extensions = self.safe_dict(error, 'extensions', {})
            error_code = self.safe_string(extensions, 'code')
            message = self.safe_string(error, 'message')
            self.throw_exactly_matched_exception(self.exceptions['exact'], error_code, feedback)
            self.throw_exactly_matched_exception(self.exceptions['exact'], message, feedback)
            self.throw_broadly_matched_exception(self.exceptions['broad'], error_code, feedback)
            self.throw_broadly_matched_exception(self.exceptions['broad'], message, feedback)
        raise ExchangeError(feedback)

    def handle_http_status_code(self, code, reason, url, method, body):
        """CCXT's mapping of an HTTP status to an error (429 RateLimitExceeded, 5xx ExchangeNotAvailable, ...), the status kept on the error as `http_status`: an HTTP 429 is the
        platform's rate limiter turning the request away BEFORE it is processed, which a caller can tell from the GraphQL GQL_ERR.THROTTLE.SOFT_LOCK (also RateLimitExceeded, but
        an error of the GraphQL layer whose place in the platform's processing is not documented)"""
        try:
            return super(OuinexBase, self).handle_http_status_code(code, reason, url, method, body)
        except BaseError as e:
            e.http_status = int(code) if code is not None else None
            if code == 429 and isinstance(e, RateLimitExceeded) and e.args and isinstance(e.args[0], str):
                e.args = (self.redact(self.id + ' ' + RATE_LIMIT_HINT + ' Platform answer: ' + e.args[0]),) + tuple(e.args[1:])
            raise

    # ------------------------------------------------------------------ helpers

    def is_excluded_id(self, market_id):
        # ids that are not tradable markets are skipped
        return market_id is None or '_' in market_id

    def tick(self, decimals):
        d = int(decimals) if decimals is not None else None
        if d is None:
            return None
        return self.parse_precision(str(d))

    def tick_number(self, decimals):
        t = self.tick(decimals)
        return self.parse_number(t)

    def timeframe_ms(self, timeframe):
        if timeframe == '1M':
            return 30 * 86400 * 1000
        return self.parse_timeframe(timeframe) * 1000

    def range_step_ms(self, timeframe):
        """timeframe length for a DATE RANGE: a month counts 31 days so the range covers the longest month (the bars are then cut by `limit`)"""
        if timeframe == '1M':
            return 31 * 86400 * 1000
        return self.timeframe_ms(timeframe)

    # ------------------------------------------------------------------ markets

    def markets_queries(self):
        spot_query = ('query { instruments(page: 1, limit: 1000) { instrument_id name base_currency_id quote_currency_id '
                      'price_decimals quantity_decimals quote_quantity_decimals price_collar is_active min_quantity '
                      'max_quantity min_quote_quantity max_quote_quantity } }')
        margin_query = ('query { margin_instruments(pager: {offset: 0, limit: 2000}) { margin_instrument_id name '
                        'base_currency_id quote_currency_id class is_active close_only min_quantity max_quantity '
                        'step_size lot_size min_leverage max_leverage price_decimals quantity_decimals market_status '
                        'funding_data { long_funding_rate short_funding_rate rate_type } } }')
        return spot_query, margin_query

    def parse_markets_payload(self, spot, margin):
        result = []
        rows = self.safe_list(spot, 'instruments', [])
        for i in range(0, len(rows)):
            if self.is_excluded_id(self.safe_string(rows[i], 'instrument_id')):
                continue
            result.append(self.parse_market(rows[i], 'spot'))
        rows = self.safe_list(margin, 'margin_instruments', [])
        for i in range(0, len(rows)):
            if self.is_excluded_id(self.safe_string(rows[i], 'margin_instrument_id')):
                continue
            result.append(self.parse_market(rows[i], 'swap'))
        return result

    def parse_market(self, market, kind):
        is_swap = (kind == 'swap')
        market_id = self.safe_string(market, 'margin_instrument_id' if is_swap else 'instrument_id')
        base_id = self.safe_string(market, 'base_currency_id')
        quote_id = self.safe_string(market, 'quote_currency_id')
        base = self.safe_currency_code(base_id)
        quote = self.safe_currency_code(quote_id)
        # Perpetuals are named in USD: BASE/USD:USD. The price is in USD;
        # margin and P&L are HELD in USDT on the platform (P&L converted at the market rate, cross_quote_price)
        # and shown here as USD, 1 USDT counted for 1 USD. Every swap therefore
        # settles in USD; the real margin currency (USDT) is settleId and info.margin_currency_id, the real quote stays
        # in quoteId and info.quote_currency_id. A swap quoted in another currency (GER40/EUR:USD) is not linear.
        # The connector SETS USD for every perpetual here, symbols included. Fees and funding do not depend on it when their row carries its own margin currency
        # (`margin_currency_id` on orders, positions and funding rows: private_base.settle_currency_of reads the row first).
        settle = 'USD' if is_swap else None
        symbol = base + '/' + quote
        if is_swap:
            symbol = symbol + ':' + settle
        active = self.safe_string(market, 'is_active') == 'on'
        if is_swap:
            active = active and (self.safe_string(market, 'close_only') != 'on')
        price_precision = self.tick_number(self.safe_integer(market, 'price_decimals'))
        entry = {
            'id': market_id,
            'symbol': symbol,
            'base': base,
            'quote': quote,
            'settle': settle,
            'baseId': base_id,
            'quoteId': quote_id,
            'settleId': 'USDT' if is_swap else None,   # the REAL margin currency (the platform holds margin and P&L in USDT)
            'type': 'swap' if is_swap else 'spot',
            'spot': not is_swap,
            'margin': False,
            'swap': is_swap,
            'future': False,
            'option': False,
            'active': active,
            'contract': is_swap,
            # linear when quoted in USD (= the settlement currency shown). A non-USD-quoted CFD (GER40/EUR:USD, USD/JPY:USD)
            # settles at a floating cross rate: neither linear nor inverse.
            'linear': (quote == 'USD') if is_swap else None,
            'inverse': False if is_swap else None,
            # quantities are expressed in BASE units (EURUSD: min 1000, step 1000, lot_size 100000;
            # XAUUSD: whole ounces, lot_size 1), so one unit of 'amount' is one unit of base:
            # contractSize = 1. The raw lot_size stays in info.
            'contractSize': 1.0 if is_swap else None,
            'expiry': None,
            'expiryDatetime': None,
            'strike': None,
            'optionType': None,
            'taker': self.market_fee_rate(market, is_swap, 'takerFee'),
            'maker': self.market_fee_rate(market, is_swap, 'makerFee'),
            'precision': {
                'amount': None,
                'price': price_precision,
            },
            'limits': {
                'leverage': {'min': None, 'max': None},
                'amount': {
                    'min': self.safe_number(market, 'min_quantity'),
                    'max': self.safe_number(market, 'max_quantity'),
                },
                'price': {'min': None, 'max': None},
                'cost': {'min': None, 'max': None},
            },
            'created': None,
            'info': self.extend(market, {'margin_currency_id': 'USDT'}) if is_swap else market,
        }
        if is_swap:
            entry['precision']['amount'] = self.safe_number(market, 'step_size')
            entry['limits']['leverage'] = {
                'min': self.safe_number(market, 'min_leverage'),
                'max': self.safe_number(market, 'max_leverage'),
            }
        else:
            entry['precision']['amount'] = self.tick_number(self.safe_integer(market, 'quantity_decimals'))
            entry['limits']['cost'] = {
                'min': self.safe_number(market, 'min_quote_quantity'),
                'max': self.safe_number(market, 'max_quote_quantity'),
            }
        return entry

    def enable_demo_trading(self, enable):
        """Freqtrade's `exchange.demo_trading` route (same signature as CCXT's): the demo hosts of `urls['test']`, i.e. set_sandbox_mode(enable). Already in the asked state: nothing to do"""
        if (getattr(self, 'isSandboxModeEnabled', False) is True) != bool(enable):
            self.set_sandbox_mode(bool(enable))
        self.options['enableDemoTrading'] = bool(enable)

    def sandbox_fees_zero(self):
        """True on the demo hosts (set_sandbox_mode(True)) unless options.sandboxFees = 'live': the demo platform charges no fee, the markets say so"""
        enabled = getattr(self, 'isSandboxModeEnabled', False) is True
        return enabled and self.safe_string(self.options, 'sandboxFees', 'zero') != 'live'

    def market_fee_rate(self, market, is_swap, option):
        """fee rate of a market from its class (see SWAP_FEE_BY_CLASS); options.takerFee / options.makerFee, when set, override every market. A class
        that is not in the table (a new product class) has no rate: None, never a guess."""
        override = self.safe_number(self.options, option)
        if override is not None:
            return override
        if self.sandbox_fees_zero():
            return 0.0
        if not is_swap:
            return SPOT_FEE
        return SWAP_FEE_BY_CLASS.get(self.safe_string(market, 'class'))

    def currencies_queries(self):
        # margin_currencies is paged (30 rows by default): ask for the full list explicitly
        spot_query = 'query { currencies(page: 1, limit: 1000) { currency_id name type precision is_active } }'
        margin_query = 'query { margin_currencies(pager: {offset: 0, limit: 2000}) { currency_id precision is_active } }'
        return spot_query, margin_query

    def parse_currencies_payload(self, spot, margin):
        result = {}
        rows = self.safe_list(margin, 'margin_currencies', [])
        for i in range(0, len(rows)):
            currency_id = self.safe_string(rows[i], 'currency_id')
            code = self.safe_currency_code(currency_id)
            result[code] = self.parse_currency(rows[i], 'margin')
        rows = self.safe_list(spot, 'currencies', [])
        for i in range(0, len(rows)):
            currency_id = self.safe_string(rows[i], 'currency_id')
            code = self.safe_currency_code(currency_id)
            result[code] = self.parse_currency(rows[i], 'spot')
        return result

    def parse_currency(self, currency, source):
        currency_id = self.safe_string(currency, 'currency_id')
        return {
            'id': currency_id,
            'code': self.safe_currency_code(currency_id),
            'name': self.safe_string(currency, 'name'),
            'type': self.safe_string(currency, 'type'),
            'active': self.safe_string(currency, 'is_active') == 'on',
            'deposit': None,
            'withdraw': None,
            'fee': None,
            'precision': self.tick_number(self.safe_integer(currency, 'precision')),
            'limits': {
                'amount': {'min': None, 'max': None},
                'withdraw': {'min': None, 'max': None},
            },
            'networks': {},
            'info': {source: currency},
        }

    # ------------------------------------------------------------------ tickers

    SWAP_TICKERS_QUERY = 'query { margin_instruments_prices { margin_instrument_id bid ask updated_at_iso } }'
    SPOT_TICKERS_QUERY = 'query { instruments(page: 1, limit: 1000) { instrument_id price { ask bid price_24h_change } } }'

    def tickers_plan(self, symbols):
        """which market types a fetch_tickers call needs -> (normalized symbols, {type: True})"""
        types = {}
        if symbols is None:
            types[self.safe_string(self.options, 'defaultType', 'swap')] = True
        else:
            symbols = self.market_symbols(symbols)
            for i in range(0, len(symbols)):
                types[self.market(symbols[i])['type']] = True
        return symbols, types

    def parse_tickers_payload(self, swap_data, spot_data, symbols):
        result = {}
        rows = self.safe_list(swap_data or {}, 'margin_instruments_prices', [])
        for i in range(0, len(rows)):
            market_id = self.safe_string(rows[i], 'margin_instrument_id')
            if self.is_excluded_id(market_id):
                continue
            market = self.safe_market_custom(market_id, 'swap')
            if market is None:
                continue
            ticker = self.parse_ticker(rows[i], market)
            result[ticker['symbol']] = ticker
        rows = self.safe_list(spot_data or {}, 'instruments', [])
        for i in range(0, len(rows)):
            market_id = self.safe_string(rows[i], 'instrument_id')
            if self.is_excluded_id(market_id):
                continue
            market = self.safe_market_custom(market_id, 'spot')
            if market is None:
                continue
            ticker = self.parse_ticker(rows[i], market)
            result[ticker['symbol']] = ticker
        return self.filter_by_array_tickers(result, 'symbol', symbols)

    def safe_market_custom(self, market_id, kind):
        """spot and swap share ids (BTCUSD): resolve by id AND type"""
        markets = self.safe_list(self.markets_by_id, market_id, [])
        for i in range(0, len(markets)):
            if markets[i]['type'] == kind:
                return markets[i]
        return None

    # ------------------------------------------------------------------ quote -> settlement rate
    #
    # A perpetual quoted in another currency than its settlement currency (GER40/EUR:USD) has its price in EUR; the platform books
    # margin, P&L, funding and fees in the settlement (back-office) currency, converting at its own rate (`cross_quote_price`).
    # Before an order that rate is not on the instrument: it is read from the platform's own FX perpetuals. The settlement
    # currency of the market (`market['settle']`) is the connector's constant USD (see parse_market: the platform does not publish
    # one per instrument); this code reads it from the market, so changing it there is enough.

    SETTLE_UNIT_ALIASES = {'USDT': 'USD'}  # the connector shows USDT as USD (same settlement unit)

    def settle_unit(self, code):
        return self.safe_string(self.SETTLE_UNIT_ALIASES, code, code)

    def settle_rate_plan(self, market):
        """-> (cache key, None, None) when quote == settle (rate 1, no request), else (cache key, route symbol, invert):
        rate = mid of the route market, or 1 / mid when invert (the FX market is SETTLE/QUOTE instead of QUOTE/SETTLE)"""
        if not market.get('contract') or market.get('settle') is None:
            raise NotSupported(self.id + ' quote to settle rate: ' + market['symbol'] + ' is not a contract market')
        quote = self.settle_unit(market['quote'])
        settle = self.settle_unit(market['settle'])
        key = quote + '>' + settle
        if quote == settle:
            return key, None, None
        direct = None
        inverse = None
        symbols = list(self.markets.keys())
        for i in range(0, len(symbols)):
            m = self.markets[symbols[i]]
            if not m.get('swap') or m.get('active') is False or self.settle_unit(m.get('settle') or '') != settle:
                continue
            base_u = self.settle_unit(m['base'])
            quote_u = self.settle_unit(m['quote'])
            if base_u == quote and quote_u == settle and direct is None:
                direct = m['symbol']
            elif base_u == settle and quote_u == quote and inverse is None:
                inverse = m['symbol']
        if direct is not None:
            return key, direct, False
        if inverse is not None:
            return key, inverse, True
        raise NotSupported(self.id + ' no FX market on the platform converts ' + market['quote'] + ' into the settlement currency ' + market['settle']
                           + ' (looked for ' + market['quote'] + '/' + market['settle'] + ' and ' + market['settle'] + '/' + market['quote'] + ' perpetuals)')

    def position_notional_hops(self, market, margin_currency, marks):
        """-> None or a list of (mid, invert) hops converting a price in the QUOTE currency of `market` into the margin currency of a
        position (`margin_currency`, the row's margin_currency_id; empty = the settlement currency of the market; USDT counts as USD).
        [] = same currency. One hop: an active swap market (quote, target) priced in `marks` (mid by platform id, the same read as
        the mark) multiplies, else (target, quote) divides. Else two hops through the settlement currency of the market. None when a
        hop has no priced market. Self-contained: no settle_rate_plan, no request."""
        if market is None or market.get('settle') is None:
            return None
        pivot = self.settle_unit(market['settle'])
        target = self.settle_unit(margin_currency) if margin_currency else pivot
        quote = self.settle_unit(market['quote'])

        def hop(source, dest):
            if source == dest:
                return []
            found = {}
            for m in self.markets.values():
                if not m.get('swap') or m.get('active') is False:
                    continue
                mid = marks.get(m['id'])
                if mid is None or not mid > 0:
                    continue
                pair = (self.settle_unit(m['base']), self.settle_unit(m['quote']))
                if pair == (source, dest) and 'direct' not in found:
                    found['direct'] = (mid, False)
                elif pair == (dest, source) and 'inverse' not in found:
                    found['inverse'] = (mid, True)
            if 'direct' in found:
                return [found['direct']]
            return [found['inverse']] if 'inverse' in found else None

        hops = hop(quote, target)
        if hops is not None:
            return hops
        first = hop(quote, pivot)
        second = hop(pivot, target)
        return None if first is None or second is None else first + second

    def settle_rates_batch_plan(self, symbols):
        """-> ({symbol: key}, {key: (route, invert)}): the contract markets among `symbols` (None = every swap), the unreadable ones
        (spot, no FX route) left out. Keys already cached are in the first dict only."""
        if symbols is None:
            symbols = [s for s, m in self.markets.items() if m.get('swap')]
        by_symbol = {}
        routes = {}
        for i in range(0, len(symbols)):
            try:
                key, route, invert = self.settle_rate_plan(self.market(symbols[i]))
            except (NotSupported, BadSymbol):
                continue
            by_symbol[self.market(symbols[i])['symbol']] = key
            if route is not None and self.cached_settle_rate(key) is None:
                routes[key] = (route, invert)
        return by_symbol, routes

    def settle_rates_from_tickers(self, by_symbol, routes, tickers, candles=None):
        """store the rates of the routes found in `tickers` (or, when a route has no bid/ask, in the 1h `candles` of that route
        {key: bars}), then answer every planned symbol that now has a rate"""
        fresh = {}
        candles = candles or {}
        for key, (route, invert) in routes.items():
            try:
                fresh[key] = self.settle_rate_from_ticker(self.safe_dict(tickers, route, {}), route, invert)
                self.store_settle_rate(key, fresh[key])
            except ExchangeNotAvailable:
                try:
                    fresh[key] = self.settle_rate_from_candles(key, candles.get(key), route, invert)
                except ExchangeNotAvailable:
                    pass  # no price on this route: the symbols that need it are left out (the single call tells why)
        result = {}
        for symbol, key in by_symbol.items():
            rate = 1.0 if key.split('>')[0] == key.split('>')[1] else fresh.get(key, self.cached_settle_rate(key))
            if rate is not None:
                result[symbol] = rate
        return result

    def settle_rates_missing_prices(self, routes, tickers):
        """{key: route} of the routes whose ticker has no usable bid/ask: the ones that need the last-candle fallback"""
        missing = {}
        for key, (route, invert) in routes.items():
            try:
                self.settle_rate_from_ticker(self.safe_dict(tickers, route, {}), route, invert)
            except ExchangeNotAvailable:
                missing[key] = route
        return missing

    def settle_rate_from_ticker(self, ticker, route, invert):
        bid = self.safe_number(ticker, 'bid')
        ask = self.safe_number(ticker, 'ask')
        if bid is None or ask is None or bid <= 0 or ask <= 0:
            raise ExchangeNotAvailable(self.id + ' quote to settle rate: no bid/ask on ' + route + ' (market closed or no price): no rate is guessed')
        mid = (bid + ask) / 2
        return float(1 / mid) if invert else float(mid)

    def settle_rate_candle_limit(self):
        """number of 1h bars to request so that the window covers options.settleRateMaxAgeHours"""
        return int(math.ceil(self.safe_number(self.options, 'settleRateMaxAgeHours', 72))) + 1

    def settle_rate_from_candles(self, key, bars, route, invert):
        """rate = close of the most recent 1h bar of the route (inverted when `invert`), if that bar is not older than
        options.settleRateMaxAgeHours; stored in the cache with source 'last_close'. Otherwise ExchangeNotAvailable: never a guess."""
        max_hours = self.safe_number(self.options, 'settleRateMaxAgeHours', 72)
        last = None
        for bar in (bars or []):
            if bar[0] is not None and bar[4] is not None and bar[4] > 0 and (last is None or bar[0] > last[0]):
                last = bar
        if last is None or self.milliseconds() - last[0] > max_hours * 3600 * 1000:
            raise ExchangeNotAvailable(self.id + ' quote to settle rate: no bid/ask on ' + route + ' (market closed or no price) and no 1h candle within '
                                       + str(max_hours) + ' hours: no rate is guessed')
        close = float(last[4])
        rate = float(1 / close) if invert else close
        self.store_settle_rate(key, rate, 'last_close', last[0])
        if route not in SETTLE_FALLBACK_WARNED:
            SETTLE_FALLBACK_WARNED.add(route)
            logger.warning('Ouinex: no bid/ask on %s (market closed): quote->settle rate %s read from the close of its last 1h candle (%s UTC)',
                           route, key, self.ymdhms(last[0]))
        return rate

    def settle_rate_source(self, symbol):
        """{'source': 'mid' | 'last_close', 'timestamp': ms} of the last rate stored for the market's currency pair (None when none was
        read yet, or when no request is needed). 'mid' = (bid + ask) / 2 of the FX route, timestamp = when it was read;
        'last_close' = close of the route's last 1h candle, timestamp = the OPEN time of that candle."""
        key = self.settle_rate_plan(self.market(symbol))[0]
        hit = self.settle_rate_cache().get(key)
        if hit is None:
            return None
        return {'source': hit[2], 'timestamp': hit[3]}

    def cached_settle_rate(self, key):
        ttl = self.safe_number(self.options, 'settleRateTtl', 60) * 1000
        cache = self.settle_rate_cache()
        hit = cache.get(key)
        if hit is not None and ttl > 0 and self.milliseconds() - hit[0] < ttl:
            return hit[1]
        return None

    def store_settle_rate(self, key, rate, source='mid', timestamp=None):
        now = self.milliseconds()
        self.settle_rate_cache()[key] = (now, rate, source, now if timestamp is None else timestamp)

    def settle_rate_cache(self):
        # not an option (options are copied and printed): a private attribute created on first use
        cache = self.__dict__.get('_ouinex_settle_rates')
        if cache is None:
            cache = {}
            self.__dict__['_ouinex_settle_rates'] = cache
        return cache

    def parse_ticker(self, ticker, market=None):
        if 'price' in ticker:  # spot: price is nested under the instrument
            price = self.safe_dict(ticker, 'price', {})
        else:
            price = ticker
        bid = self.safe_number(price, 'bid')
        ask = self.safe_number(price, 'ask')
        last = None
        mode = self.options.get('tickerLast')
        if mode is not None and mode != 'mid':
            raise BadRequest(self.id + " options.tickerLast must be None or 'mid', got " + str(mode))
        if mode == 'mid' and bid is not None and ask is not None:
            last = (bid + ask) / 2
        return self.safe_ticker({
            'symbol': market['symbol'],
            'timestamp': self.parse8601(self.safe_string(price, 'updated_at_iso')),
            'datetime': self.safe_string(price, 'updated_at_iso'),
            'high': None,
            'low': None,
            'bid': bid,
            'bidVolume': None,
            'ask': ask,
            'askVolume': None,
            'vwap': None,
            'open': None,
            'close': last,
            'last': last,
            'previousClose': None,
            'change': None,
            'percentage': self.safe_number(price, 'price_24h_change'),
            'average': None,
            'baseVolume': None,  # no public trade tape
            'quoteVolume': None,
            'info': ticker,
        }, market)

    # ------------------------------------------------------------------ OHLCV

    def ohlcv_request(self, market, timeframe, since, limit):
        """-> (api, query, variables, key, limit): the GraphQL request of a fetch_ohlcv call.
        Windows: [since, since + limit * timeframe] (both bounds inclusive) when since is given, otherwise [now - limit * timeframe, now]:
        it holds `limit` or `limit + 1` bar opens, and parse_ohlcv_payload cuts the surplus. The cap sent (`l`) is limit + 1, so the platform
        (which keeps the most recent rows past the cap) never drops the bar of `since`; for the monthly step (31 days of window per bar) it is larger."""
        self.ohlcv_volume_mode()  # a wrong options.ohlcvVolume fails here, before any request
        if timeframe not in self.timeframes:
            raise BadRequest(self.id + ' fetch_ohlcv() unsupported timeframe ' + str(timeframe) + ', use ' + ', '.join(list(self.timeframes.keys())))
        max_limit = self.safe_integer(self.options, 'fetchOHLCVMaxLimit', 10000)
        default_limit = self.safe_integer(self.options, 'fetchOHLCVDefaultLimit', 100)
        if limit is None:
            limit = default_limit
        if limit <= 0:
            raise BadRequest(self.id + ' fetch_ohlcv() limit must be a positive number of bars, got ' + str(limit))
        limit = min(limit, max_limit)
        step = self.range_step_ms(timeframe)
        if since is None:
            time_to = self.milliseconds()
            time_from = time_to - limit * step
        else:
            time_from = since
            time_to = min(self.milliseconds(), since + limit * step)
        # date_range bounds are INCLUSIVE and read as UTC ('YYYY-MM-DD HH:MM:SS')
        # CCXT's ymdhms ROUNDS to the nearest second: the window is cut to whole seconds here, from floored and to ceiled, so it never loses the edge it was asked for
        date_range = {'time_from': self.ymdhms(int(time_from) // 1000 * 1000), 'time_to': self.ymdhms(-(-int(time_to) // 1000) * 1000)}
        periodicity = self.timeframes[timeframe]
        if market['swap']:
            query = ('query($i: String!, $d: DateRangeInput, $l: Int) { margin_instrument_price_bars(instrument_id: $i, periodicity: ' + periodicity +
                     ', limit: $l, date_range: $d) { open high low close volume_from volume_to updated_at_iso } }')
            key = 'margin_instrument_price_bars'
            api = 'margin'
        else:
            query = ('query($i: String!, $d: DateRangeInput, $l: Int) { instrument_price_bars(instrument_id: $i, periodicity: ' + periodicity +
                     ', limit: $l, date_range: $d) { open high low close volume_from volume_to ts_iso } }')
            key = 'instrument_price_bars'
            api = 'spot'
        sent_cap = limit + limit // 9 + 2 if timeframe == '1M' else limit + 1  # a 31-day step covers up to 31/28 months per step
        return api, query, {'i': market['id'], 'd': date_range, 'l': sent_cap}, key, limit

    def parse_ohlcv_payload(self, data, key, market, timeframe, since, limit):
        rows = self.safe_list(data, key, [])
        result = self.parse_ohlcvs(rows, market, timeframe, None, None)  # ascending, no extra trimming here
        result = self.sort_by(result, 0)
        if len(result) > limit:
            result = result[0:limit] if since is not None else result[len(result) - limit:]
        return result

    def ohlcv_volume_mode(self):
        """options.ohlcvVolume -> None (volume column None), ('value', x) or ('field', name); BadRequest naming the allowed values otherwise"""
        value = self.options.get('ohlcvVolume')
        if value is None:
            return None
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered == 'nan':
                return ('value', float('nan'))
            if lowered in ('0', 'zero'):
                return ('value', 0.0)
            if value in ('volume_from', 'volume_to'):
                return ('field', value)
        elif not isinstance(value, bool) and isinstance(value, (int, float)):
            if value == 0:
                return ('value', 0.0)
            if math.isnan(value):
                return ('value', float('nan'))
        raise BadRequest(self.id + " options.ohlcvVolume must be None (volume None), 'nan', 0 ('0' and 'zero' are accepted) or, as an older option, "
                         "'volume_from' / 'volume_to'; got " + repr(value))

    def parse_ohlcv(self, ohlcv, market=None):
        mode = self.ohlcv_volume_mode()
        if mode is None:
            volume = None
        elif mode[0] == 'value':
            volume = mode[1]
        else:
            volume = self.safe_number(ohlcv, mode[1])
        timestamp = self.parse8601(self.safe_string_2(ohlcv, 'updated_at_iso', 'ts_iso'))
        return [
            timestamp,
            self.safe_number(ohlcv, 'open'),
            self.safe_number(ohlcv, 'high'),
            self.safe_number(ohlcv, 'low'),
            self.safe_number(ohlcv, 'close'),
            volume,
        ]

    # ------------------------------------------------------------------ leverage and margin mode (EMULATED, no venue call)
    # The venue takes the leverage on every order and its margin is cross per wallet: nothing to set on the venue side.

    def leverage_market(self, symbol):
        """the perpetual market of a symbol (markets must be loaded); BadSymbol for a spot symbol"""
        if symbol is None:
            raise ArgumentsRequired(self.id + ' a symbol is required')
        market = self.market(symbol)
        if not market['swap']:
            raise BadSymbol(self.id + ' leverage exists on perpetual markets only, ' + str(symbol) + ' is not one')
        return market

    def checked_leverage(self, market, leverage, caller):
        """leverage as an int, InvalidOrder when it is outside the instrument's bounds (never clamped: a silent change of leverage is a
        change of risk). Raised before any request."""
        try:
            value = float(leverage)
        except (TypeError, ValueError):
            raise InvalidOrder(self.id + ' ' + caller + '() leverage must be a number, got ' + repr(leverage))
        minimum = market['limits']['leverage']['min']
        maximum = market['limits']['leverage']['max']
        if (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
            raise InvalidOrder(self.id + ' ' + caller + '() leverage ' + str(leverage) + ' is outside the bounds of ' + market['symbol'] + ': minimum '
                               + str(minimum) + ', maximum ' + str(maximum) + ' (it is refused, not clamped)')
        if isinstance(leverage, bool) or not math.isfinite(value) or value != int(value):  # the platform takes an Int: 2.5 is refused, never cut to 2 (a silent change of risk)
            raise InvalidOrder(self.id + ' ' + caller + '() leverage must be a whole number, got ' + repr(leverage) + ' (it is refused, not rounded)')
        return int(value)

    def emulated_set_leverage(self, leverage, symbol):
        market = self.leverage_market(symbol)
        if isinstance(leverage, bool) or not isinstance(leverage, (int, float)) or leverage != int(leverage) or leverage < 1:
            raise BadRequest(self.id + ' set_leverage() leverage must be an integer >= 1, got ' + repr(leverage))
        leverage = int(leverage)
        minimum = market['limits']['leverage']['min']
        maximum = market['limits']['leverage']['max']
        if (maximum is not None and leverage > maximum) or (minimum is not None and leverage < minimum):
            raise BadRequest(self.id + ' set_leverage() leverage ' + str(leverage) + ' is outside the bounds of ' + market['symbol'] + ': minimum '
                             + str(minimum) + ', maximum ' + str(maximum))
        stored = self.options.get('leverageBySymbol')
        if stored is None:
            stored = self.options['leverageBySymbol'] = {}
        stored[market['symbol']] = leverage
        return {'info': {'emulated': True}, 'symbol': symbol, 'leverage': leverage}

    def stored_leverage(self, market):
        """leverage set with set_leverage for this market, else options.defaultLeverage, else None"""
        stored = self.safe_value(self.safe_dict(self.options, 'leverageBySymbol', {}), market['symbol'])
        return stored if stored is not None else self.safe_value(self.options, 'defaultLeverage')

    def emulated_fetch_leverage(self, symbol):
        market = self.leverage_market(symbol)
        value = self.stored_leverage(market)
        return {'info': {'emulated': True}, 'symbol': market['symbol'], 'marginMode': 'cross', 'longLeverage': value, 'shortLeverage': value}

    def emulated_set_margin_mode(self, margin_mode):
        if str(margin_mode).lower() != 'cross':
            raise NotSupported(self.id + ' set_margin_mode() Ouinex margin is cross per wallet, ' + str(margin_mode) + ' is not available')
        return {'info': {'emulated': True}, 'marginMode': 'cross'}

    # ------------------------------------------------------------------ order book

    def ws_url(self, api):
        return self.urls['api'][api].replace('https://', 'wss://').replace('http://', 'ws://') + '/graphql'

    def order_book_request(self, market):
        # only price and quantity are requested for each level, nothing else
        if market['swap']:
            query = ('subscription($i: String!) { margin_orderbook(instrument_id: $i) { instrument_id ts buy { price quantity } sell { price quantity } } }')
            return 'margin', query, 'margin_orderbook'
        query = ('subscription($i: String!) { orderbook(instrument_id: $i) { instrument_id ts buy { price quantity } sell { price quantity } } }')
        return 'spot', query, 'orderbook'

    def ws_step(self, message, state, query, variables, api):
        """graphql-transport-ws state machine, one received message at a time.
        -> (messages to send, data or None); data is the first 'next' payload, ie the snapshot"""
        kind = message.get('type')
        if kind == 'connection_ack' and not state.get('subscribed'):
            state['subscribed'] = True
            return [self.json({'id': '1', 'type': 'subscribe', 'payload': {'query': query, 'variables': variables}})], None
        if kind == 'ping':
            return [self.json({'type': 'pong'})], None
        if kind == 'next':
            payload = message.get('payload') or {}
            if payload.get('errors'):
                self.handle_errors(200, 'OK', self.ws_url(api), 'WS', {}, '', payload, {}, '')
            return [self.json({'id': '1', 'type': 'complete'})], (payload.get('data') or {})
        if kind == 'error':
            self.handle_errors(200, 'OK', self.ws_url(api), 'WS', {}, '', {'errors': message.get('payload') or []}, {}, '')
            raise ExchangeError(self.id + ' ' + self.json(message))
        if kind == 'complete':
            raise ExchangeError(self.id + ' subscription completed without data')
        return [], None

    def finish_order_book(self, data, key, symbol, limit):
        book = self.safe_dict(data, key)
        if book is None:
            raise ExchangeError(self.id + ' fetch_order_book() empty snapshot ' + self.json(data))
        return self.parse_order_book_custom(book, symbol, limit)

    def parse_order_book_custom(self, book, symbol, limit=None):
        ts = self.safe_string(book, 'ts')
        timestamp = None
        if ts is not None:
            # swap: epoch milliseconds as a string; spot: 'YYYY-MM-DD HH:MM:SS' (UTC)
            timestamp = self.parse_to_int(ts) if ts.isdigit() else self.parse8601(ts)
        bids = []
        asks = []
        for side, target in (('buy', bids), ('sell', asks)):
            levels = self.safe_list(book, side, [])
            for i in range(0, len(levels)):
                target.append([self.safe_number(levels[i], 'price'), self.safe_number(levels[i], 'quantity')])
        # bids descending, asks ascending (the venue does not guarantee the order)
        bids = self.sort_by(bids, 0, True)
        asks = self.sort_by(asks, 0)
        orderbook = self.parse_order_book({'bids': bids, 'asks': asks}, symbol, timestamp, 'bids', 'asks', 0, 1)
        if limit is not None:
            orderbook['bids'] = orderbook['bids'][0:limit]
            orderbook['asks'] = orderbook['asks'][0:limit]
        return orderbook
