# -*- coding: utf-8 -*-
"""Pure (I/O free) part of the PRIVATE API of the Ouinex connector: GraphQL texts, parsers, the reduce-only
plan, the recovery matcher. The sync class (`ouinex.py`) adds the transport around these building blocks.

Every field name below is one the platform accepts.
"""

import logging
import re

from ccxt.base.errors import ArgumentsRequired, ExchangeError, InvalidOrder
from ccxt.base.precise import Precise

logger = logging.getLogger(__name__)
HISTORY_CACHE_TILES = 2000  # bound of the in-process cache of ended funding tiles (LRU)
HISTORY_CLAMP_WARNED = set()  # the methods that already warned (once per process) about a `since` clamped to options.maxHistoryDays

POSITION_FIELDS = ('margin_position_id wallet_id instrument_id side leverage amount entry_price start_ask_price '
                   'start_bid_price stop_loss take_profit pnl total_pnl funding_fee_amount value margin cross_quote_price '
                   'margin_currency_id start_ts start_ts_iso start_ts_timestamp updated_at updated_at_iso')
ORDER_FIELDS = ('margin_order_id margin_position_id wallet_id margin_currency_id instrument_id side type status '
                'quantity executed_quantity price ask bid fee_amount cross_quote_price leverage stop_loss take_profit time_in_force '
                'expires_at message created_at created_at_iso created_at_timestamp updated_at updated_at_iso '
                'updated_at_timestamp advanced_type advanced_order_id')

SIGNIN_MUTATION = ('mutation($k: String!, $s: String!) { service_signin(service_api_key: $k, service_api_secret: $s) { jwt } }')
# one row per (wallet, currency): the main wallet has the id MAIN, a sub-wallet an UUID
BALANCE_QUERY = ('query { accounts_balances(hide_zero_balances: on) { currency_id total_balance free_balance exposed_balance wallet_id } }')
# margin_balance_details(wallet_id) (MARGIN host): the row of the account of the key. free_balance = equity - margin, equity = cash + floating PnL; NO currency field.
# The row is matched on wallet_id, never taken blindly. The wallet id is written INTO the text, never declared as a variable, and checked against a strict pattern first.
MARGIN_BALANCE_FIELDS = 'wallet_id free_balance equity pnl unsettled_balance'
SAFE_ID = re.compile(r'^[A-Za-z0-9_-]{1,64}$')


def margin_balance_query(wallet_id):
    if not SAFE_ID.match(str(wallet_id)):
        raise ValueError('margin_balance_details: a wallet id that is not a plain id')
    return 'query { margin_balance_details(wallet_id: "%s") { %s } }' % (wallet_id, MARGIN_BALANCE_FIELDS)
# wallets: forbidden to a key without the permission (PERMS_GUARD_RESTRICT_ABSENT); a key that may read it gives the names
WALLETS_QUERY = 'query { wallets { wallets { wallet_id name type created_at } } }'
# open_margin_positions(wallet_id: String, pager: PagerInput): an absent variable is an omitted argument
POSITIONS_QUERY = ('query($w: String, $p: PagerInput) { open_margin_positions(wallet_id: $w, pager: $p) { '
                   + POSITION_FIELDS + ' } }')
# closed_margin_positions(wallet_id, dateRange, pager) { ... } as documented (positions.md); only what the funding mapping needs
# wallet_id: WITHOUT it these four lists (closed positions, open / closed orders, funding) only return MAIN rows,
# with it only the rows of that wallet. The connector therefore ALWAYS passes it (one query per wallet).
CLOSED_POSITIONS_QUERY = ('query($w: String, $d: DateRangeInput, $p: PagerInput) { closed_margin_positions(wallet_id: $w, dateRange: $d, pager: $p) '
                          '{ margin_position_id instrument_id wallet_id } }')
OPEN_ORDERS_QUERY = 'query($w: String, $p: PagerInput!) { open_margin_orders(wallet_id: $w, pager: $p) { ' + ORDER_FIELDS + ' } }'
# closed_margin_orders: the same fields as open_margin_orders. It has NO order-id argument, but it accepts
# dateRange (`YYYY-MM-DD HH:MM:SS`, UTC, rows of the requested window only), so the platform does the date filtering.
CLOSED_ORDERS_QUERY = ('query($w: String, $d: DateRangeInput, $p: PagerInput!) { closed_margin_orders(wallet_id: $w, dateRange: $d, '
                       'pager: $p) { ' + ORDER_FIELDS + ' } }')
# margin_order(margin_order_id: String!): ONE order by id, the same fields (it comes back in one
# request, whatever its age and its wallet; an unknown id is the GraphQL error "Margin order not found <id>", mapped to OrderNotFound)
ORDER_QUERY = 'query($i: String!) { margin_order(margin_order_id: $i) { ' + ORDER_FIELDS + ' } }'
# light PUBLIC query (margin host, no token): fetch_status answers from it, fetch_time reads the HTTP Date header of its answer
LIGHT_PUBLIC_QUERY = 'query { margin_instruments(pager: {offset: 0, limit: 1}) { margin_instrument_id } }'
FUNDING_QUERY = ('query($w: String, $d: DateRangeInput, $p: PagerInput) { margin_funding_fees(wallet_id: $w, dateRange: $d, pager: $p) '
                 '{ margin_position_id amount updated_at_iso margin_currency_id } }')
CLOSE_POSITION_MUTATION = 'mutation($p: String!) { close_margin_position(margin_position_id: $p) }'
# cancel_margin_order(margin_order_id: String!): the platform answers `true`, no selection set.
# If a schema ever wants a selection set, it is retried ONCE with CANCEL_WITH_SELECTION
# (a validation error stops the request before execution, so the retry cannot cancel twice).
CANCEL_MUTATION = 'mutation($i: String!) { cancel_margin_order(margin_order_id: $i) }'
CANCEL_WITH_SELECTION = 'mutation($i: String!) { cancel_margin_order(margin_order_id: $i) { margin_order_id status } }'
CREATE_RESPONSE = 'margin_order_id margin_position_id status instrument_id side leverage quantity'

# ---- SPOT private texts: create_order, cancel_order, open_orders,
# closed_orders (wallet_id is MANDATORY and always sent; the lists are per wallet), trades (per user, no wallet filter).
SPOT_ORDER_FIELDS = ('order_id client_order_id type side status price stop_price quantity executed_quantity remaining_quantity quantity_mode '
                     'instrument_id message time_in_force vwap wallet_id created_at_iso updated_at_iso expires_at_iso fees { currency_id amount type }')
SPOT_CREATE_MUTATION = ('mutation CreateOrder($wallet_id: String!, $instrument_id: String!, $type: OrderType!, $side: OrderSide!, $quantity: Float!, '
                        '$time_in_force: OrderTimeInForce!, $price: Float, $stop_price: Float, $post_only: ToggleSwitch, $client_order_id: String, '
                        '$quantity_mode: OrderQuantityMode, $expires_at: String) { create_order(wallet_id: $wallet_id, instrument_id: $instrument_id, '
                        'type: $type, side: $side, quantity: $quantity, time_in_force: $time_in_force, price: $price, stop_price: $stop_price, '
                        'post_only: $post_only, client_order_id: $client_order_id, quantity_mode: $quantity_mode, expires_at: $expires_at) { '
                        + SPOT_ORDER_FIELDS + ' } }')
SPOT_CANCEL_MUTATION = 'mutation($i: String!) { cancel_order(order_id: $i) }'
SPOT_CANCEL_WITH_SELECTION = 'mutation($i: String!) { cancel_order(order_id: $i) { order_id status } }'


def spot_orders_query(key, by_order_id=False):
    """open_orders / closed_orders of ONE wallet, filtered by instrument and client_order_id `by_order_id`
    adds the order_id filter argument: when the platform refuses it, the connector falls back by itself."""
    declared = '$w: String!, $i: String, $c: String, $p: PagerInput'
    passed = 'wallet_id: $w, instrument_id: $i, client_order_id: $c, pager: $p'
    if by_order_id:
        declared = '$w: String!, $i: String, $c: String, $o: String, $p: PagerInput'
        passed = 'wallet_id: $w, instrument_id: $i, client_order_id: $c, order_id: $o, pager: $p'
    return 'query(' + declared + ') { ' + key + '(' + passed + ') { ' + SPOT_ORDER_FIELDS + ' } }'


PAGE = 100
MAIN_WALLET = 'MAIN'
ALL_WALLETS = 'all'
WALLET_ID_PATTERN = re.compile(r'^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$')
WALLET_NAMES_FORBIDDEN = ('this API key cannot read wallet names: enable the permission to read wallets on the key (Ouinex account settings), '
                          'or address the sub-wallet by its id (see fetch_wallets())')

# `has` flags of the private API, shared by the sync class (implemented) and the async class (runs the sync code in a thread)
PRIVATE_HAS = {
    'createOrder': True,
    'createLimitOrder': True,
    'createMarketOrder': True,
    'cancelOrder': True,
    'fetchOrder': True,  # one request, any age (margin_order)
    'fetchOrders': True,
    'fetchOpenOrders': True,
    'fetchClosedOrders': True,
    'fetchMyTrades': 'emulated',  # swap and spot: one trade per executed order, built from the orders
    'createMarketBuyOrderWithCost': True,  # spot only: quantity_mode quote
    'fetchBalance': True,
    'fetchPositions': True,
    'fetchPosition': True,  # one symbol, one wallet; flat structure when none
    'fetchFundingHistory': True,
    'closePosition': True,
    'reduceOnly': 'emulated',  # see create_order
    'setLeverage': 'emulated',  # stored in options.leverageBySymbol, sent with every order: the venue has no leverage setting
    'fetchLeverage': 'emulated',
    'setMarginMode': 'emulated',  # cross only (the venue margin is cross per wallet): a no-op
    # ---- advanced orders: unified helpers over create_order params
    'createStopOrder': True,  # perpetual: create_stop_order stop_market / stop_limit; spot: stop_market / stop_limit order
    'createStopLimitOrder': True,
    'createStopMarketOrder': True,
    'createTriggerOrder': True,
    'createStopLossOrder': True,  # perpetual: the stop-loss CARRIED BY an open position (update_open_margin_position; needs the position); spot: conditional order (disabled)
    'createTakeProfitOrder': True,  # same, the take-profit of the position
    'createOrderWithTakeProfitAndStopLoss': True,  # perpetual: the legs ATTACHED to the position of an entry (params.stopLoss / params.takeProfit)
    'createTrailingPercentOrder': True,
    'createTrailingAmountOrder': True,
    # ---- exchange-specific (no unified form in CCXT)
    'createOcoOrder': True,
    'createOtoOrder': True,
    'createTwapOrder': True,
    'pauseTwapOrder': True,
    'resumeTwapOrder': True,
    'createIcebergOrder': True,
    'createScaledOrder': True,
    'estimateIcebergOrder': True,
    'estimateScaledOrder': True,
    'setStopPreset': True,
    'setTrailingPreset': True,
    'cancelStopPreset': True,
    'cancelTrailingPreset': True,
    'fetchChildOrders': True,
    'fetchStopOrder': True, 'fetchStopOrders': True, 'cancelStopOrder': True,
    'fetchOcoOrder': True, 'fetchOcoOrders': True, 'cancelOcoOrder': True,
    'fetchOtoOrder': True, 'fetchOtoOrders': True, 'cancelOtoOrder': True,
    'fetchTwapOrder': True, 'fetchTwapOrders': True, 'cancelTwapOrder': True,
    'fetchIcebergOrder': True, 'fetchIcebergOrders': True, 'cancelIcebergOrder': True,
    'fetchScaledOrder': True, 'fetchScaledOrders': True, 'cancelScaledOrder': True,
}

# order features per market type, in the CCXT `features` format (set in describe(); CCXT builds `exchange.features` from it)
PRIVATE_FEATURES = {
    'default': {
        'fetchMyTrades': {'marginMode': False, 'limit': None, 'daysBack': None, 'untilDays': None, 'symbolRequired': False},
        'fetchOrder': {'marginMode': False, 'trigger': True, 'trailing': False, 'symbolRequired': False},
        'fetchOpenOrders': {'marginMode': False, 'limit': None, 'trigger': True, 'trailing': False, 'symbolRequired': False},
        'fetchOrders': {'marginMode': False, 'limit': None, 'daysBack': None, 'untilDays': None, 'trigger': True, 'trailing': False,
                        'symbolRequired': False},
        'fetchClosedOrders': {'marginMode': False, 'limit': None, 'daysBack': None, 'daysBackCanceled': None, 'untilDays': None, 'trigger': True,
                              'trailing': False, 'symbolRequired': False},
        'fetchOHLCV': {'limit': 10000},
    },
    'spot': {
        'extends': 'default',
        'createOrder': {
            'marginMode': False,
            'triggerPrice': True,  # stop_market / stop_limit order
            'triggerPriceType': None,
            'triggerDirection': False,
            'stopLossPrice': False,  # spot conditional orders (create_conditional_order: take-profit / stop-loss / OCO) are disabled: use triggerPrice (stop_market / stop_limit)
            'takeProfitPrice': False,
            'attachedStopLossTakeProfit': None,  # the legs attached to an entry order exist on the platform but are not implemented
            'timeInForce': {'IOC': True, 'FOK': True, 'PO': True, 'GTD': False},
            'hedged': False,
            'trailing': False,
            'iceberg': False,
            'leverage': False,
            'marketBuyByCost': True,
            'marketBuyRequiresPrice': False,
            'selfTradePrevention': False,
        },
    },
    'forDerivatives': {
        'extends': 'default',
        'createOrder': {
            'marginMode': False,  # cross margin per wallet, nothing to choose
            'triggerPrice': True,  # create_stop_order stop_market / stop_limit: ENTRIES only (refused on the closing side of an open position)
            'triggerPriceType': None,  # the platform has no trigger price type (last / mark / index)
            'triggerDirection': False,  # derived by the platform, an output only
            'stopLossPrice': True,  # the stop_loss of an OPEN position (closing side, whole position, cancelled with it); with takeProfitPrice, both legs (the natural OCO)
            'takeProfitPrice': True,
            'attachedStopLossTakeProfit': {'triggerPriceType': None, 'price': False},  # params.stopLoss / params.takeProfit: market, whole position
            'timeInForce': {'IOC': False, 'FOK': False, 'PO': False, 'GTD': False},  # ignored on a perpetual (GTC is set by CCXT)
            'hedged': False,
            'trailing': True,  # the trailing PRESET of an open position (closing side, whole position)
            'iceberg': True,  # params.icebergAmount -> create_iceberg_order
            'leverage': True,
            'marketBuyByCost': False,
            'marketBuyRequiresPrice': False,
            'selfTradePrevention': False,
        },
    },
    'swap': {
        'linear': {'extends': 'forDerivatives'},
        'inverse': {'extends': 'forDerivatives'},  # no inverse product exists; the block keeps a lookup by `market['linear']` of a non-USD CFD from failing
    },
}


def create_mutation(order_type, with_price):
    """`type` is an INLINE literal (market, or limit with a price)."""
    if order_type not in ('market', 'limit'):
        raise InvalidOrder('ouinex: order type must be market or limit')
    declared = ('$instrument_id: String!, $side: MarginPositionSide!, $leverage: Int!, $quantity: Float!, '
                '$wallet_id: String, $stop_loss: Float, $take_profit: Float')
    passed = ('instrument_id: $instrument_id, side: $side, type: ' + order_type + ', leverage: $leverage, '
              'quantity: $quantity, wallet_id: $wallet_id, stop_loss: $stop_loss, take_profit: $take_profit')
    if with_price:
        declared += ', $price: Float'
        passed += ', price: $price'
    return ('mutation OpenMarginOrder(' + declared + ') { create_margin_order(' + passed + ') { ' + CREATE_RESPONSE + ' } }')


class OuinexPrivateBase(object):
    """mixin of pure helpers (put it before the CCXT Exchange class)"""

    # ------------------------------------------------------------------ balance

    def row_wallet(self, row):
        """wallet of a raw row; a row without wallet_id is read as the main wallet"""
        return self.safe_string(row, 'wallet_id') or MAIN_WALLET

    def parse_balance_payload(self, data, wallet=ALL_WALLETS, kind='swap'):
        """accounts_balances -> CCXT balance. The venue returns ONE ROW PER (wallet, currency): only the rows of `wallet` are
        kept, and `wallet` = 'all' sums every wallet. All the raw rows stay in info.
        kind 'swap' (default): the margin is held in USDT and shown as USD (1 USDT = 1 USD): the USDT rows feed the code
        `USD`, there is NO separate `USDT` entry (it would count the same money twice), and info.collateral_currency = 'USDT'.
        kind 'spot': the raw currencies, no conversion.
        A swap balance always has a `USD` entry, empty when no USDT is held (callers can rely on it). A wallet margined in another currency does not come through here: see parse_margin_balance."""
        rows = self.safe_list(data, 'accounts_balances', [])
        result = {'info': {'accounts_balances': rows}}
        swap = (kind != 'spot')
        if swap:
            result['info']['collateral_currency'] = 'USDT'
        for i in range(0, len(rows)):
            if wallet != ALL_WALLETS and self.row_wallet(rows[i]) != wallet:
                continue
            code = self.safe_currency_code(self.safe_string(rows[i], 'currency_id'))
            if swap:
                if code == 'USDT':
                    code = 'USD'
            account = result.get(code) or {'free': '0', 'total': '0'}
            account['free'] = Precise.string_add(account['free'], self.safe_string(rows[i], 'free_balance', '0'))
            account['total'] = Precise.string_add(account['total'], self.safe_string(rows[i], 'total_balance', '0'))
            result[code] = account
        if swap and 'USD' not in result:  # swaps settle in USD: always present, even empty
            result['USD'] = {'free': '0', 'total': '0'}
        return self.safe_balance(result)

    def parse_margin_balance(self, data, detail, code, source, wallet):
        """swap balance of a wallet margined in a currency other than USDT (ZAR...): ONE entry under the margin currency code, from margin_balance_details:
        total = equity, free = free_balance, used = total - free (safe_balance). The raw accounts_balances rows and the margin row stay in info."""
        rows = self.safe_list(data, 'accounts_balances', [])
        equity = self.safe_string(detail, 'equity')
        free = self.safe_string(detail, 'free_balance')
        if equity is None or free is None:
            raise ExchangeError(self.id + ' margin_balance_details has no equity / free_balance for wallet ' + wallet)
        result = {'info': {'accounts_balances': rows, 'margin_balance_details': detail, 'margin_currency': code, 'margin_currency_source': source},
                  code: {'free': free, 'total': equity}}
        return self.safe_balance(result)

    def parse_wallets_payload(self, balances, names):
        """accounts_balances rows (+ the rows of `wallets` when the key may read it) -> [{id, name, isMain, balances}].
        MAIN is always listed; a wallet with no balance row only appears when `wallets` listed it."""
        order = [MAIN_WALLET]
        found = {MAIN_WALLET: {}}
        for i in range(0, len(balances)):
            wallet = self.row_wallet(balances[i])
            if wallet not in found:
                found[wallet] = {}
                order.append(wallet)
            code = self.safe_currency_code(self.safe_string(balances[i], 'currency_id'))
            found[wallet][code] = {'free': self.safe_number(balances[i], 'free_balance'), 'total': self.safe_number(balances[i], 'total_balance'),
                                   'exposed': self.safe_number(balances[i], 'exposed_balance')}
        name_of = {}
        for i in range(0, len(names or [])):
            wallet = self.safe_string(names[i], 'wallet_id')
            if wallet is None:
                continue
            name_of[wallet] = self.safe_string(names[i], 'name')
            if wallet not in found:
                found[wallet] = {}
                order.append(wallet)
        return [{'id': w, 'name': name_of.get(w), 'isMain': w == MAIN_WALLET, 'balances': found[w]} for w in order]

    def match_wallets_by_name(self, wallets, name):
        """ids of the wallets called `name`: exact match first, a case-insensitive one only when there is no exact match"""
        exact = [w['id'] for w in wallets if w['name'] == name]
        if exact:
            return exact
        return [w['id'] for w in wallets if w['name'] is not None and w['name'].lower() == name.lower()]

    # ------------------------------------------------------------------ orders

    def parse_order_status(self, status, closed=None, message=None):
        """values of `status`: completed, cancelled, rejected, partially_filled.
        Any other value is
        read as open when it comes from open_margin_orders. A partially_filled order from the CLOSED list is final
        (IOC market order that found only part of the depth): it is `closed` with filled < amount."""
        if status == 'completed':
            return 'closed'
        if status == 'cancelled' or status == 'canceled':
            if message is not None and 'expired' in message.lower():
                return 'expired'
            return 'canceled'
        if status == 'rejected':
            return 'rejected'
        if status == 'partially_filled':
            return 'closed' if closed else 'open'
        return 'canceled' if closed else 'open'

    def is_closed_row(self, row):
        """is the order of a `margin_order` answer final? (that query does not say which list it comes from) completed, cancelled and
        rejected are; partially_filled is final for a market order (IOC that found part of the depth) and still resting for a limit
        order; any other status (requested, pending, ...) is an order still alive."""
        status = self.safe_string(row, 'status')
        if status in ('completed', 'cancelled', 'canceled', 'rejected'):
            return True
        return status == 'partially_filled' and self.safe_string(row, 'type') == 'market'

    def history_tiles(self, since, until=None, method='history'):
        """[{'time_from', 'time_to'}] DateRangeInput of the windows that cover [since, until], NEWEST first. `until` defaults to now + 60 s. `since` is required (ArgumentsRequired).
        DETERMINISTIC: a window no wider than options.historyTileDays (3) is ONE window, never split. A wider one is split on a fixed UTC grid (boundaries at multiples of
        historyTileDays since the epoch): the newest tile ends at `until`, the oldest starts at `since`, each tile overlaps the next older one by 1 second (the overlap is removed by id).
        time_from is floored and time_to ceiled to the whole second (the format has no milliseconds), so a window never loses the edge it was asked for.
        A `since` older than now - options.maxHistoryDays is clamped to that bound, with ONE warning per process and per `method`; a `since` after the end is clamped to it.
        Why tiles: a per-user history query given a wide dateRange ending now can return an INCOMPLETE list, with no error; the same period read in small windows is complete."""
        if since is None:
            raise ArgumentsRequired('ouinex ' + method + '() a history read needs a `since` (milliseconds)')
        now = self.milliseconds()
        tile = int(self.safe_number(self.options, 'historyTileDays', 3) * 86400000)
        bound = now - int(self.safe_number(self.options, 'maxHistoryDays', 400) * 86400000)
        if since < bound:
            if method not in HISTORY_CLAMP_WARNED:
                HISTORY_CLAMP_WARNED.add(method)
                logger.warning('Ouinex: %s: since is older than options.maxHistoryDays (%s days): the read starts at that bound. Raise options.maxHistoryDays to read further back',
                               method, self.safe_number(self.options, 'maxHistoryDays', 400))
            since = bound
        end = int(until if until is not None else now + 60000)
        since = min(int(since), end)

        def window(low, high):
            return {'time_from': self.ymdhms(low // 1000 * 1000), 'time_to': self.ymdhms(-(-high // 1000) * 1000)}
        if end - since <= tile:
            return [window(since, end)]
        tiles = []
        edge = end
        while True:
            low = (edge - 1) // tile * tile  # the grid boundary just under the edge
            low_used = max(low, since)
            tiles.append(window(low_used, edge if len(tiles) == 0 else edge + 1000))
            if low_used <= since:
                break
            edge = low
        return tiles

    def remember_limit_price(self, order_id, price):
        """the venue lists a RESTING limit order with price null: remember the price sent. Bounded: an entry
        leaves as soon as the order is read as no longer open (parse_order), and at most options.limitPricesMax are kept
        (oldest dropped first) for orders that are never read again."""
        cache = self.options['limitPrices']
        cache[order_id] = price
        limit = self.safe_integer(self.options, 'limitPricesMax', 1000)
        while len(cache) > limit:
            del cache[next(iter(cache))]

    def settle_currency_of(self, market, row=None):
        """the currency a fee or a funding amount of a perpetual is booked in: the ROW's margin currency when the row carries one (order, position and funding rows do:
        `margin_currency_id`, USDT shown as USD like everywhere in the connector), else the market's settlement currency, else None. The row first because the exchange does not
        publish a settlement currency per instrument (`margin_instruments` has no such field): `market['settle']` is the connector's own constant (USD for every perpetual,
        set in one place, base.parse_market), while the row is what the platform booked."""
        margin = self.safe_string(row, 'margin_currency_id') if row is not None else None
        if margin is not None:
            return self.settle_unit(self.safe_currency_code(margin))
        if market is not None and market.get('settle'):
            return market['settle']
        return None

    def parse_order(self, order, market=None, closed=None):
        market_id = self.safe_string(order, 'instrument_id')
        if market is None and market_id is not None:
            market = self.safe_market_custom(market_id, 'swap')
        order_type = self.safe_string(order, 'type')
        message = self.safe_string(order, 'message')
        status = self.parse_order_status(self.safe_string(order, 'status'), closed, message)
        order_id = self.safe_string(order, 'margin_order_id')
        price = self.safe_string(order, 'price')
        cache = self.options.get('limitPrices')
        if price is None and order_type == 'limit' and cache is not None and order_id is not None:
            # the venue returns price null on a resting limit order: use the price this process sent
            price = self.safe_string(cache, order_id)
            if status != 'open' and order_id in cache:
                del cache[order_id]  # the order no longer rests: forget it, so the cache never grows over weeks
        filled = self.safe_string(order, 'executed_quantity')
        amount = self.safe_string(order, 'quantity')
        has_fill = filled is not None and Precise.string_gt(filled, '0')
        fee_cost = self.safe_number(order, 'fee_amount')
        fee = None
        settle = self.settle_currency_of(market, order)
        if fee_cost is not None:
            # the fee is booked in the order's margin currency (USDT shown as USD), else the market's settlement currency (settle_currency_of); the raw one stays in info
            fee = {'currency': settle, 'cost': fee_cost}
        elif has_fill and status == 'closed':
            # a FILLED order with no fee_amount was charged nothing (some instruments carry no commission, the spread only): 0.0 and not None, a None made Freqtrade read the order again and again
            fee = {'currency': settle, 'cost': 0.0}
        timestamp = self.parse8601(self.safe_string(order, 'created_at_iso'))
        tif = self.safe_string(order, 'time_in_force')
        # `price` is the EXECUTED price once something is filled (market fills carry the ask/bid
        # at execution), and the order price of a limit order that has not traded yet.
        return self.safe_order({
            'id': self.safe_string(order, 'margin_order_id'),
            'clientOrderId': None,  # the venue has no client order id (no idempotence)
            'info': order,
            'timestamp': timestamp,
            'datetime': self.iso8601(timestamp),
            'lastTradeTimestamp': self.parse8601(self.safe_string(order, 'updated_at_iso')) if has_fill else None,
            'lastUpdateTimestamp': self.parse8601(self.safe_string(order, 'updated_at_iso')),
            'status': status,
            'symbol': market['symbol'] if market is not None else None,
            'type': order_type,
            'timeInForce': tif.upper() if tif is not None else None,
            'postOnly': False,
            'reduceOnly': None,
            'side': self.safe_string(order, 'side'),
            'price': price if (order_type == 'limit' and not has_fill) else None,
            'average': price if has_fill else None,
            'amount': amount,
            'filled': filled if filled is not None else '0',
            'remaining': None,
            'cost': None,
            'stopLossPrice': self.safe_number(order, 'stop_loss'),
            'takeProfitPrice': self.safe_number(order, 'take_profit'),
            'trades': None,
            'fee': fee,
        }, market)

    def parse_created_order(self, created, market, order_type, amount, price):
        """answer of create_margin_order: it carries NO executed quantity or price, so a `closed` status would read as an
        unfilled closed order: the order is reported `open` with filled 0 (callers then fetch_order for the real state)"""
        order = self.parse_order(dict(created, type=order_type, quantity=created.get('quantity', amount)), market, False)
        if order['status'] == 'closed':
            order['status'] = 'open'
        order['filled'] = 0.0
        order['remaining'] = order['amount']
        if order_type == 'limit' and order['price'] is None:
            order['price'] = price
        return order

    def parse_trade_from_order(self, order):
        """one trade per executed order (the venue has no trades endpoint): emulated"""
        if not order['filled'] or order['average'] is None:
            return None
        return self.safe_trade({
            'id': order['id'],
            'order': order['id'],
            'info': {'emulated': True, 'order': order['info']},
            'timestamp': order['lastTradeTimestamp'] or order['timestamp'],
            'datetime': self.iso8601(order['lastTradeTimestamp'] or order['timestamp']),
            'symbol': order['symbol'],
            'type': order['type'],
            'side': order['side'],
            'takerOrMaker': 'taker' if order['type'] == 'market' else None,
            'price': order['average'],
            'amount': order['filled'],
            'cost': None,
            'fee': order['fee'],
        })

    # ------------------------------------------------------------------ spot orders and trades

    SPOT_FINAL_STATUSES = ('completed', 'cancelled', 'canceled', 'rejected')

    def is_spot_closed_row(self, row):
        return self.safe_string(row, 'status') in self.SPOT_FINAL_STATUSES

    def parse_spot_order(self, order, closed=None, market=None):
        """spot open_orders / closed_orders / create_order row -> CCXT order. A spot order carries its client_order_id, its executed
        quantity, its vwap and its fees AS DELIVERED: a fee can be in the BASE currency (ETH bought: the fee is in ETH), so the fee
        currency is the delivered one, never assumed. In quantity_mode 'quote' quantity and executed_quantity are in the QUOTE currency."""
        market_id = self.safe_string(order, 'instrument_id')
        if market is None and market_id is not None:
            market = self.safe_market_custom(market_id, 'spot')
        raw_type = self.safe_string(order, 'type')
        order_type = {'stop_market': 'market', 'stop_limit': 'limit'}.get(raw_type, raw_type)  # a spot stop order: CCXT type + triggerPrice
        is_quote = self.safe_string(order, 'quantity_mode') == 'quote'
        quantity = self.safe_string(order, 'quantity')
        executed = self.safe_string(order, 'executed_quantity')
        price = self.safe_string(order, 'price')
        has_fill = executed is not None and Precise.string_gt(executed, '0')
        average = self.safe_string(order, 'vwap')
        if average is None and has_fill and order_type == 'market':
            average = price  # a market order carries the executed price in price
        amount, filled, remaining, cost = quantity, executed, self.safe_string(order, 'remaining_quantity'), None
        if is_quote:
            amount, remaining, cost, filled = None, None, executed, '0'
            if has_fill and average is not None and Precise.string_gt(average, '0'):
                filled = Precise.string_div(executed, average)  # base quantity = quote spent / price
        fees = []
        raw_fees = self.safe_list(order, 'fees', [])
        for i in range(0, len(raw_fees)):
            fees.append({'currency': self.safe_currency_code(self.safe_string(raw_fees[i], 'currency_id')), 'cost': self.safe_number(raw_fees[i], 'amount')})
        timestamp = self.parse8601(self.safe_string(order, 'created_at_iso'))
        updated = self.parse8601(self.safe_string(order, 'updated_at_iso'))
        tif = self.safe_string(order, 'time_in_force')
        if closed is None:
            closed = self.is_spot_closed_row(order)
        return self.safe_order({
            'id': self.safe_string(order, 'order_id'),
            'clientOrderId': self.safe_string(order, 'client_order_id'),
            'info': order,
            'timestamp': timestamp,
            'datetime': self.iso8601(timestamp),
            'lastTradeTimestamp': updated if has_fill else None,
            'lastUpdateTimestamp': updated,
            'status': self.parse_order_status(self.safe_string(order, 'status'), closed, self.safe_string(order, 'message')),
            'symbol': market['symbol'] if market is not None else None,
            'type': order_type,
            'timeInForce': tif.upper() if tif is not None else None,
            'postOnly': None,  # not returned by the venue
            'reduceOnly': False,
            'side': self.safe_string(order, 'side'),
            'price': price if order_type == 'limit' else None,
            'triggerPrice': self.safe_string(order, 'stop_price'),
            'average': average if has_fill else None,
            'amount': amount,
            'filled': filled if filled is not None else '0',
            'remaining': remaining,
            'cost': cost,
            'trades': None,
            'fee': fees[0] if len(fees) == 1 else None,
            'fees': fees,
        }, market)

    def match_client_order_id(self, rows, client_order_id):
        """the ONE row whose client_order_id EQUALS `client_order_id` (never a prefix), else None. Two different orders with the same
        client id = ambiguous = None (a duplicate id is never guessed)."""
        found = {}
        for i in range(0, len(rows)):
            if self.safe_string(rows[i], 'client_order_id') == client_order_id:
                found[self.safe_string(rows[i], 'order_id', '')] = rows[i]
        return list(found.values())[0] if len(found) == 1 else None

    # ------------------------------------------------------------------ positions

    def parse_position(self, position, mark_price=None, hops=None):
        """notional = amount x PRICE OF THE DAY in the MARGIN currency of the position (the currency its margin and P&L are booked in), not read from the position row.
        `mark_price` = mid of the public bid/ask (quote currency); `hops` = [(mid, invert), ...] of the FX markets
        that convert the quote currency (position_notional_hops, same price read; [] = no conversion). Without either the notional stays None rather than wrong."""
        market = self.safe_market_custom(self.safe_string(position, 'instrument_id'), 'swap')
        contracts = self.safe_number(position, 'amount')
        notional = None
        if contracts is not None and mark_price is not None and hops is not None:
            value = Precise.string_mul(self.number_to_string(contracts), self.number_to_string(mark_price))
            for mid, invert in hops:
                mid = self.number_to_string(mid)
                value = Precise.string_div(value, mid) if invert else Precise.string_mul(value, mid)
            notional = float(value)
        timestamp = self.parse8601(self.safe_string(position, 'start_ts_iso'))
        # safe_position derives a notional from contracts x markPrice (quote currency) when it is None: hide the mark from it then, restore after
        parsed = self.safe_position({
            'info': position,
            'id': self.safe_string(position, 'margin_position_id'),
            'symbol': market['symbol'] if market is not None else None,
            'timestamp': timestamp,
            'datetime': self.iso8601(timestamp),
            'lastUpdateTimestamp': self.parse8601(self.safe_string(position, 'updated_at_iso')),
            'hedged': False,
            'side': 'long' if self.safe_string(position, 'side') == 'buy' else 'short',
            'contracts': contracts,
            'contractSize': 1.0,
            'entryPrice': self.safe_number(position, 'entry_price'),
            'markPrice': mark_price if notional is not None else None,
            'notional': notional,
            'leverage': self.safe_number(position, 'leverage'),
            'collateral': None,
            'initialMargin': self.safe_number(position, 'margin'),
            'maintenanceMargin': None,
            'initialMarginPercentage': None,
            'maintenanceMarginPercentage': None,
            'unrealizedPnl': self.safe_number(position, 'pnl'),
            'realizedPnl': None,
            'liquidationPrice': None,  # the venue exposes none (the connector reports none)
            'marginMode': 'cross',
            'percentage': None,
            'stopLossPrice': self.safe_number(position, 'stop_loss'),
            'takeProfitPrice': self.safe_number(position, 'take_profit'),
        })
        parsed['markPrice'] = mark_price
        if parsed.get('initialMarginPercentage') is None:  # CCXT derives it from 4.5.89 on: set here so every supported version gives the same value
            parsed['initialMarginPercentage'] = self.derive_initial_margin_percentage(parsed)
        return parsed

    def derive_initial_margin_percentage(self, position):
        """margin / notional when both are known (and the margin is above 0), else 1 / leverage; None when neither is possible or the position is empty"""
        contracts = self.safe_string(position, 'contracts')
        if contracts is not None and Precise.string_eq(contracts, '0'):
            return None
        margin = self.safe_string(position, 'initialMargin')
        notional = self.safe_string(position, 'notional')
        leverage = self.safe_string(position, 'leverage')
        has_margin = margin is not None and Precise.string_gt(margin, '0')
        result = None
        if has_margin and notional is not None and Precise.string_gt(notional, '0'):
            result = Precise.string_div(margin, notional)
        elif leverage is not None and Precise.string_gt(leverage, '0') and (has_margin or margin is None):
            result = Precise.string_div('1', leverage)
        if result is not None and Precise.string_gt(result, '0'):
            return self.parse_number(result)
        return None

    def plan_reduce_only(self, symbol, order_side, amount, positions):
        """-> (amount to send, position). The venue nets: an order opposite to the position REDUCES it, and one larger than
        the position would FLIP it, so the amount is capped at the position and the side is checked."""
        positions = [p for p in positions if p['symbol'] == symbol]
        if len(positions) == 0:
            raise InvalidOrder(self.id + ' reduceOnly order on ' + symbol + ' but no open position')
        if len(positions) > 1:
            raise InvalidOrder(self.id + ' reduceOnly order on ' + symbol + ' is ambiguous: ' + str(len(positions)) +
                               ' open positions (several wallets? pass params.walletId, or params.accountId)')
        position = positions[0]
        if position['contracts'] is None:
            raise InvalidOrder(self.id + ' reduceOnly order on ' + symbol + ': the size of the open position is unreadable. Nothing was sent')
        closing_side = 'sell' if position['side'] == 'long' else 'buy'
        if order_side != closing_side:
            raise InvalidOrder(self.id + ' reduceOnly ' + order_side + ' on a ' + position['side'] + ' position would add to it, not reduce it')
        return min(amount, position['contracts']), position

    # ------------------------------------------------------------------ funding

    def parse_funding_row(self, row, symbol, market=None):
        timestamp = self.parse8601(self.safe_string(row, 'updated_at_iso'))
        if market is None and symbol is not None and symbol in (self.markets or {}):
            market = self.markets[symbol]
        return {
            'info': row,
            'symbol': symbol,
            'code': self.settle_currency_of(market, row),  # the row's margin currency (USDT shown as USD: 1 USDT = 1 USD), else the market's; the raw one stays in info
            'timestamp': timestamp,
            'datetime': self.iso8601(timestamp),
            'id': (self.safe_string(row, 'margin_position_id') or '') + ':' + self.safe_string(row, 'updated_at_iso', ''),
            'amount': self.safe_number(row, 'amount'),  # trader's point of view: negative = paid, positive = received
        }

    # ------------------------------------------------------------------ recovery after a network cut

    def match_recovered_order(self, rows, market_id, side, quantity, t0):
        """raw order rows (open + closed) -> the ONE row that can be the order lost in a network cut, else None:
        same instrument, same side, same quantity, created after t0 - recoveryWindow. Two candidates = ambiguous = None."""
        window = self.safe_integer(self.options, 'recoveryWindow', 5000)
        found = {}
        for i in range(0, len(rows)):
            row = rows[i]
            if self.safe_string(row, 'instrument_id') != market_id or self.safe_string(row, 'side') != side:
                continue
            row_quantity = self.safe_number(row, 'quantity')
            # exactly, as decimals: a tolerance would take a neighbour on the amount grid for the lost order (1e-9 x 1e9 = 1 unit) and give the user
            # another order's id. A miss is the safe direction: the state stays UNKNOWN and the user is told to read the list
            if row_quantity is None or not Precise.string_eq(self.number_to_string(row_quantity), self.number_to_string(quantity)):
                continue
            created = self.parse8601(self.safe_string(row, 'created_at_iso'))
            if created is None or created < t0 - window:
                continue
            found[self.safe_string(row, 'margin_order_id')] = row
        return list(found.values())[0] if len(found) == 1 else None
