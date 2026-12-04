# -*- coding: utf-8 -*-
"""Pure (I/O free) part of the ADVANCED ORDERS of the platform: GraphQL texts, request plans, parsers.
The sync class adds the transport around these building blocks (`advanced.py`); the async class delegates to it.

Every operation, argument and field name below comes from the platform's published reference. Where the reference is silent, the code does not invent a name.
"""

import logging
import re

from ccxt.base.errors import ArgumentsRequired, BadRequest, InvalidOrder, NotSupported
from ccxt.base.precise import Precise

logger = logging.getLogger(__name__)
# the params of the dedicated creators: create_order refuses them (see refuse_dedicated_params)
TWAP_PARAMS = ('frequency', 'duration', 'executionStrategy', 'sliceType', 'priceTolerancePercent')
SCALED_PARAMS = ('slicesConfig', 'distribution', 'variance', 'numberOfOrders', 'priceRangeStart', 'priceRangeEnd')
OTO_PARAMS = ('primaryType', 'primaryAmount', 'primaryPrice', 'secondarySide', 'secondaryType', 'secondaryAmount', 'secondaryPrice')
LEGACY_WARNED = []  # one warning per process for the legacy attached stop-loss / take-profit scalar (options.legacyAttachedStopLossPrice)

# ---------------------------------------------------------------------------------------------------- selections (answer shapes)
STOP_FIELDS = ('stop_order_id instrument_id side stop_order_type status termination_reason termination_detail quantity leverage wallet_id '
               'trigger_price trigger_direction limit_price retracement_type callback_rate callback_distance activation_price best_price '
               'is_activated take_profit stop_loss autoscale_tp_sl created_at updated_at')
OCO_FIELDS = ('oco_order_id instrument_id side status termination_reason termination_detail quantity leverage wallet_id tp_trigger_price '
              'tp_trigger_direction tp_order_type tp_limit_price sl_trigger_price sl_trigger_direction sl_order_type sl_limit_price '
              'triggered_leg created_at updated_at')
OTO_FIELDS = ('oto_order_id instrument_id side status leverage wallet_id primary_order_type primary_price primary_quantity secondary_side '
              'secondary_order_type secondary_price secondary_quantity primary_order_id secondary_order_id termination_reason '
              'termination_detail created_at updated_at')
TWAP_FIELDS = ('twap_order_id instrument_id side status termination_reason termination_detail total_quantity executed_quantity frequency '
               'duration total_slices execution_strategy slice_order_type start_time end_time next_execution_time limit_price '
               'price_tolerance_percent slices_executed slices_failed average_execution_price leverage wallet_id created_at updated_at '
               'progress_percent')
ICEBERG_FIELDS = ('iceberg_order_id instrument_id side status termination_reason termination_detail total_quantity executed_quantity '
                  'display_quantity placement_type limit_price leverage wallet_id average_execution_price created_at updated_at')
SCALED_FIELDS = ('scaled_order_id instrument_id side status termination_reason termination_detail total_quantity executed_quantity '
                 'number_of_orders price_range_start price_range_end leverage wallet_id average_execution_price orders_executed '
                 'orders_failed created_at updated_at')
# presets: only the names the reference gives (arguments, statuses, the two trailing fields it quotes).
STOP_PRESET_FIELDS = 'preset_id preset_type trigger_price target_sl_price status'
TRAILING_PRESET_FIELDS = 'preset_id retracement_type callback_rate callback_distance activation_price action_price is_activated status'
# the stop / take-profit CARRIED BY A POSITION (update_open_margin_position, documented: `stop_loss` / `take_profit`, null clears, omitted = unchanged)
POSITION_STOP_FIELDS = 'margin_position_id instrument_id side leverage amount stop_loss take_profit'
TRAILING_PRESET_READ_FIELDS = TRAILING_PRESET_FIELDS + ' margin_position_id created_at updated_at'
# closed_margin_positions of ONE wallet and instrument, newest first BY DEFAULT (`instrument_id` filters): what a position-stop read needs (how the position ended, at what price). A PARTIAL close is a SEPARATE row with a NEW id (never the position id), so a lookup by the position id finds the final close only.
CLOSED_POSITION_STOP_QUERY = ('query($w: String, $i: String, $p: PagerInput) { closed_margin_positions(wallet_id: $w, instrument_id: $i, '
                              'pager: $p) { margin_position_id instrument_id wallet_id side leverage amount entry_price exit_price '
                              'stop_loss take_profit close_reason close_reason_code start_ts_iso end_ts_iso pnl total_pnl funding_fee_amount cross_quote_price } }')
TRAILING_PRESETS_QUERY = 'query($p: String) { trailing_presets(margin_position_id: $p) { ' + TRAILING_PRESET_READ_FIELDS + ' } }'
CANCEL_STOP_PRESET_MUTATION = 'mutation($i: String!) { cancel_stop_preset(preset_id: $i) }'
CANCEL_TRAILING_PRESET_MUTATION = 'mutation($i: String!) { cancel_trailing_preset(preset_id: $i) }'
CONDITIONAL_FIELDS = ('conditional_order_id client_conditional_order_id serial_id wallet_id instrument_id entry_order_id attachment_type type side '
                      'quantity_mode requested_quantity activated_quantity executed_quantity remaining_quantity status status_reason expires_at '
                      'created_at updated_at')

# kind -> everything that differs between the six server-side objects. `open` / `closed`: the statuses a list of that group asks for
# (the platform takes ONE status per list query). `tag` = AdvancedOrderType, the tag a child order carries.
ADVANCED = {
    'stop': {'id': 'stop_order_id', 'one': 'stop_order', 'many': 'stop_orders', 'cancel': 'cancel_stop_order', 'fields': STOP_FIELDS,
             'tag': 'stop_order', 'quantity': 'quantity', 'open': ('active', 'triggered'), 'closed': ('completed', 'cancelled')},
    'oco': {'id': 'oco_order_id', 'one': 'oco_order', 'many': 'oco_orders', 'cancel': 'cancel_oco_order', 'fields': OCO_FIELDS,
            'tag': 'oco_order', 'quantity': 'quantity', 'open': ('active', 'tp_triggered', 'sl_triggered'), 'closed': ('completed', 'cancelled')},
    'oto': {'id': 'oto_order_id', 'one': 'oto_order', 'many': 'oto_orders', 'cancel': 'cancel_oto_order', 'fields': OTO_FIELDS,
            'tag': 'oto_order', 'quantity': 'primary_quantity', 'open': ('active', 'primary_executed'), 'closed': ('completed', 'cancelled')},
    'twap': {'id': 'twap_order_id', 'one': 'twap_order', 'many': 'twap_orders', 'cancel': 'cancel_twap_order', 'fields': TWAP_FIELDS,
             'tag': 'twap', 'quantity': 'total_quantity', 'open': ('active', 'paused'), 'closed': ('completed', 'cancelled')},
    'iceberg': {'id': 'iceberg_order_id', 'one': 'iceberg_order', 'many': 'iceberg_orders', 'cancel': 'cancel_iceberg_order',
                'fields': ICEBERG_FIELDS, 'tag': 'iceberg', 'quantity': 'total_quantity', 'open': ('active',), 'closed': ('completed', 'cancelled')},
    'scaled': {'id': 'scaled_order_id', 'one': 'scaled_order', 'many': 'scaled_orders', 'cancel': 'cancel_scaled_order', 'fields': SCALED_FIELDS,
               'tag': 'scaled_order', 'quantity': 'total_quantity', 'open': ('active',), 'closed': ('completed', 'cancelled')},
}
KINDS = tuple(ADVANCED.keys())
ADVANCED_TAGS = {spec['tag']: kind for kind, spec in ADVANCED.items()}  # AdvancedOrderType -> kind

STOP_ARGS = {'instrument_id': 'String!', 'side': 'MarginPositionSide!', 'quantity': 'Float!', 'leverage': 'Int!', 'trigger_price': 'Float',
             'limit_price': 'Float', 'callback_rate': 'Float', 'callback_distance': 'Float', 'activation_price': 'Float', 'take_profit': 'Float',
             'stop_loss': 'Float', 'wallet_id': 'String'}
# the platform's create_oco_order is NEVER sent (its legs are standalone stops: not cancelled with the position, they open one when they trigger)
OCO_ARGS = {'instrument_id': 'String!', 'side': 'MarginPositionSide!', 'quantity': 'Float!', 'leverage': 'Int!', 'tp_trigger_price': 'Float!',
            'tp_limit_price': 'Float', 'sl_trigger_price': 'Float!', 'sl_limit_price': 'Float', 'wallet_id': 'String'}
OTO_ARGS = {'instrument_id': 'String!', 'side': 'MarginPositionSide!', 'leverage': 'Int!', 'primary_price': 'Float', 'primary_quantity': 'Float!',
            'secondary_side': 'MarginPositionSide!', 'secondary_price': 'Float', 'secondary_quantity': 'Float!', 'wallet_id': 'String'}
TWAP_ARGS = {'instrument_id': 'String!', 'side': 'MarginPositionSide!', 'leverage': 'Int!', 'total_quantity': 'Float!', 'duration': 'Int!',
             'limit_price': 'Float', 'price_tolerance_percent': 'Float', 'wallet_id': 'String'}
ICEBERG_ARGS = {'instrument_id': 'String!', 'side': 'MarginPositionSide!', 'leverage': 'Int!', 'total_quantity': 'Float!', 'display_quantity': 'Float',
                'number_of_slices': 'Int', 'limit_price': 'Float', 'wallet_id': 'String'}
SCALED_ARGS = {'instrument_id': 'String!', 'side': 'MarginPositionSide!', 'leverage': 'Int!', 'total_quantity': 'Float!', 'number_of_orders': 'Int!',
               'price_range_start': 'Float!', 'price_range_end': 'Float!', 'slices_config': '[ScaledOrderSliceConfigInput!]!', 'wallet_id': 'String'}
UPDATE_POSITION_ARGS = {'margin_position_id': 'String!', 'leverage': 'Int!', 'stop_loss': 'Float', 'take_profit': 'Float'}
STOP_PRESET_ARGS = {'margin_position_id': 'String!', 'trigger_price': 'Float!', 'target_sl_price': 'Float'}
TRAILING_PRESET_ARGS = {'margin_position_id': 'String!', 'callback_rate': 'Float', 'callback_distance': 'Float', 'activation_price': 'Float'}
ESTIMATE_ICEBERG_ARGS = {'instrument_id': 'String!', 'total_quantity': 'Float!', 'display_quantity': 'Float', 'number_of_orders': 'Int'}
ESTIMATE_SCALED_ARGS = {'instrument_id': 'String!', 'total_quantity': 'Float!', 'number_of_orders': 'Int!', 'price_range_start': 'Float!',
                        'price_range_end': 'Float!', 'variance': 'Int'}
ESTIMATE_ICEBERG_FIELDS = 'total_quantity display_quantity number_of_orders'
ESTIMATE_SCALED_FIELDS = 'index price rate amount'
CONDITIONAL_ARGS = {'wallet_id': 'String', 'client_conditional_order_id': 'String', 'instrument_id': 'String!', 'side': 'OrderSide!', 'quantity': 'Float!',
                    'take_profit': 'ConditionalOrderLegInput', 'stop_loss': 'ConditionalOrderLegInput', 'expires_at': 'DateTime'}

STOP_ORDER_TYPES = ('stop_market', 'stop_limit', 'trailing_stop')
RETRACEMENT_TYPES = ('percentage', 'distance')
ORDER_TYPES = ('market', 'limit')
TWAP_FREQUENCIES = ('MIN_1', 'MIN_3', 'MIN_5', 'MIN_10', 'MIN_15', 'MIN_20', 'MIN_30')
TWAP_STRATEGIES = ('uniform', 'randomized')
ICEBERG_PLACEMENTS = ('fixed_price', 'chase_taker')
STOP_PRESET_TYPES = ('break_even', 'stop_win')
SCALED_DISTRIBUTIONS = ('flat', 'increasing', 'decreasing', 'custom')
CONDITIONAL_OPEN = ('waiting_entry', 'active', 'executing', 'queued')
CONDITIONAL_CLOSED = ('completed', 'cancelled', 'rejected', 'unprotected')
CONDITIONAL_STATUSES = CONDITIONAL_OPEN + CONDITIONAL_CLOSED
LEG_EXECUTIONS = ('market', 'limit')
LEG_REFERENCES = ('last_trade', 'orderbook')
TWAP_MINUTES = (5, 1440)  # duration of a TWAP order: MINUTES
TWAP_FREQUENCY_MINUTES = {'MIN_1': 1, 'MIN_3': 3, 'MIN_5': 5, 'MIN_10': 10, 'MIN_15': 15, 'MIN_20': 20, 'MIN_30': 30}
TRAILING_PERCENT_RANGE = (0.01, 50.0)  # callback rate in percent, the platform's own bounds (GQL_ERR.STOP_ORDER.INVALID_CALLBACK_RATE)
# the stop of a POSITION is read and cancelled through a SYNTHETIC id: <position id>:<leg>[@<price>[~<amount>]][#<nonce>]. leg: sl | tp | sltp | trail. The optional
# @price pins the id to the level it was set at (Freqtrade stores one order per placement; an id that does not change would hide a replaced stop); ~amount (only after
# @price) pins it to the SIZE of the position it was set for, so a placement reads `canceled` once an entry fill (DCA) changed the size, and Freqtrade sets the stop again
# for the new size; #nonce (digits) makes two placements at the SAME level distinct ids (Freqtrade's order table is unique on the id) and is ignored when the stop is matched.
# An id without ~amount reads exactly as before (level only).
SYNTHETIC_STOP_ID = re.compile(r'^(?P<pid>[^:@\s]+):(?P<leg>sltp|sl|tp|trail)(?:@(?P<price>[0-9.eE+-]+)(?:~(?P<amount>[0-9.eE+-]+))?)?(?:#(?P<nonce>[0-9]+))?$')
SPOT_STOP_TYPES = {'market': 'stop_market', 'limit': 'stop_limit'}  # CCXT type + triggerPrice -> platform type (spot create_order)

# order statuses of every advanced object that are NOT final (the child order is being, or still to be, placed)
# the whitelist of status literals a list query may carry, per kind (a status is an inline enum literal, never a free string)
STATUS_LITERALS = {kind: tuple(spec['open']) + tuple(spec['closed']) for kind, spec in ADVANCED.items()}


def graphql_mutation(alias, root, arg_types, variables, inline, selection):
    """`mutation Alias($a: T, ...) { root(a: $a, ..., enum: literal) { selection } }` built from the variables that are really set (an absent
    variable is an omitted argument). `inline` = {argument: enum literal}: enums are inline literals (as `type: market` in create_margin_order),
    each one validated by the caller against its whitelist."""
    declared = []
    passed = []
    for name, gql_type in arg_types.items():
        if variables.get(name) is not None:
            declared.append('$' + name + ': ' + gql_type)
            passed.append(name + ': $' + name)
    for name, literal in inline.items():
        passed.append(name + ': ' + literal)
    return 'mutation ' + alias + '(' + ', '.join(declared) + ') { ' + root + '(' + ', '.join(passed) + ') { ' + selection + ' } }'


def graphql_read(root, arg_types, variables, inline, selection):
    """same as graphql_mutation, for a query (anonymous)"""
    declared = []
    passed = []
    for name, gql_type in arg_types.items():
        if variables.get(name) is not None:
            declared.append('$' + name + ': ' + gql_type)
            passed.append(name + ': $' + name)
    for name, literal in inline.items():
        passed.append(name + ': ' + literal)
    head = 'query(' + ', '.join(declared) + ') ' if declared else 'query '
    return head + '{ ' + root + ('(' + ', '.join(passed) + ')' if passed else '') + ' { ' + selection + ' } }'


def advanced_one_query(kind):
    spec = ADVANCED[kind]
    return 'query($i: String!) { ' + spec['one'] + '(' + spec['id'] + ': $i) { ' + spec['fields'] + ' } }'


def advanced_list_query(kind, status=None):
    """stop_orders / oco_orders / ...: wallet_id, instrument_id, ONE status (inline literal from the kind's whitelist), newest first (`sort: {direction:
    DESC}`: the default is ASC), pager, dateRange. The same list holds every status, there is no history query."""
    spec = ADVANCED[kind]
    passed = 'wallet_id: $w, instrument_id: $i'
    if status is not None:
        if status not in STATUS_LITERALS[kind]:
            raise ArgumentsRequired('ouinex: status of a ' + kind + ' order must be one of ' + ', '.join(STATUS_LITERALS[kind]) + ', got ' + str(status))
        passed += ', status: ' + status
    passed += ', sort: {direction: DESC}, pager: $p, dateRange: $d'
    return ('query($w: String, $i: String, $d: DateRangeInput, $p: PagerInput) { ' + spec['many'] + '(' + passed + ') { ' + spec['fields'] + ' } }')


def advanced_cancel_mutation(kind):
    spec = ADVANCED[kind]
    return 'mutation($i: String!) { ' + spec['cancel'] + '(' + spec['id'] + ': $i) }'


def twap_control_mutation(root):
    if root not in ('pause_twap_order', 'resume_twap_order'):
        raise ArgumentsRequired('ouinex: unknown TWAP control ' + str(root))
    return 'mutation($i: String!) { ' + root + '(twap_order_id: $i) }'


def conditional_list_query(statuses=None):
    """conditional_orders(instrument_id, wallet_id, status[], pager): spot take-profit / stop-loss / OCO (no single-read query exists)"""
    passed = 'wallet_id: $w, instrument_id: $i'
    if statuses:
        for s in statuses:
            if s not in CONDITIONAL_STATUSES:
                raise ArgumentsRequired('ouinex: conditional order status must be one of ' + ', '.join(CONDITIONAL_STATUSES) + ', got ' + str(s))
        passed += ', status: [' + ', '.join(statuses) + ']'
    passed += ', pager: $p'
    return 'query($w: String, $i: String, $p: PagerInput) { conditional_orders(' + passed + ') { ' + CONDITIONAL_FIELDS + ' } }'


CONDITIONAL_CANCEL_MUTATION = ('mutation($i: String!) { cancel_conditional_order(conditional_order_id: $i) { conditional_order_id status status_reason } }')


class OuinexAdvancedBase(object):
    """mixin of pure helpers (put it before the other mixins, with the CCXT Exchange class last)"""

    # ------------------------------------------------------------------ request planning (derivatives)

    def attached_leg(self, params, key):
        """params.stopLoss / params.takeProfit -> the trigger price of the stop-loss / take-profit ATTACHED to the position (a number, or
        {'triggerPrice': p}); None when absent. The platform's attached legs are market only and cover the whole position: a limit leg, a
        partial amount or a price type is refused (NotSupported), never dropped silently."""
        value = params.get(key)
        if value is None:
            return None
        if isinstance(value, dict):
            unsupported = [k for k in value.keys() if k not in ('triggerPrice', 'type')]
            if unsupported or (value.get('type') not in (None, 'market')):
                raise NotSupported(self.id + ' create_order() params.' + key + ' on a perpetual is the leg attached to the position: market only, whole position '
                                   '(only triggerPrice is supported, got ' + ', '.join(sorted(value.keys())) + ')')
            value = value.get('triggerPrice')
        number = self.parse_number(value)
        if number is None:
            raise ArgumentsRequired(self.id + ' create_order() params.' + key + ' needs a triggerPrice')
        return number

    def refuse_dedicated_params(self, params):
        """create_order never places a TWAP, a scaled order or an OTO: their params are REFUSED (InvalidOrder naming the dedicated method), never ignored (the call would
        go out as a plain order that fills at once). Raised before any request."""
        for keys, method in ((TWAP_PARAMS, 'create_twap_order(symbol, side, amount, duration, params)'), (SCALED_PARAMS, 'create_scaled_order'), (OTO_PARAMS, 'create_oto_order')):
            for key in keys:
                if self.safe_value(params, key) is not None:
                    raise InvalidOrder(self.id + ' create_order() params.' + key + ' belongs to ' + ('a TWAP' if method.startswith('create_twap') else 'a scaled' if method == 'create_scaled_order' else 'an OTO') +
                                       ' order, which create_order does not place: use ' + method + '. Nothing was sent')

    def swap_order_plan(self, order_type, params):
        """which platform operation a perpetual create_order call is. -> {'route': 'margin' | 'stop' | 'trailing' | 'protective' | 'iceberg', ...}

          triggerPrice                          -> 'stop'       create_stop_order stop_market / stop_limit: an ENTRY only (decided under the lock, see create_advanced_locked)
          trailingPercent / trailingAmount      -> 'trailing'   the TRAILING PRESET of an open position (closing side); a standalone trailing stop is refused
          stopLossPrice / takeProfitPrice       -> 'protective' the stop_loss / take_profit CARRIED BY the open position (update_open_margin_position), cancelled by the
                                                                platform with the position; both together = the natural OCO
          icebergAmount / numberOfSlices / placementType -> 'iceberg'    create_iceberg_order (any of the three: never a plain limit order; without a displayed amount the iceberg refuses)
          anything else                         -> 'margin'     create_margin_order (params.stopLoss / params.takeProfit attached to the position)

        Legacy (options.legacyAttachedStopLossPrice): a scalar stopLossPrice / takeProfitPrice means a leg attached to the position of an ENTRY, except on a reduceOnly
        order: a closing order is never an entry, so stopLossPrice / takeProfitPrice with reduceOnly is the stop of the open position
        (the 'protective' route), as without the option. Otherwise every Freqtrade stop (stopLossPrice + reduceOnly) would become an exit order with attached legs,
        which is refused, and Freqtrade would then exit the trade at market."""
        trigger = self.safe_number_2(params, 'triggerPrice', 'stopPrice')
        sl_price = self.safe_number(params, 'stopLossPrice')
        tp_price = self.safe_number(params, 'takeProfitPrice')
        percent = self.safe_number(params, 'trailingPercent')
        amount = self.safe_number(params, 'trailingAmount')
        activation = self.safe_number(params, 'trailingTriggerPrice')
        iceberg = self.safe_number(params, 'icebergAmount')
        iceberg_given = iceberg is not None or self.safe_value(params, 'icebergAmount') is not None or self.safe_value(params, 'numberOfSlices') is not None or self.safe_value(params, 'placementType') is not None
        if iceberg is None and self.safe_value(params, 'icebergAmount') is not None:
            raise InvalidOrder(self.id + ' create_order() params.icebergAmount must be a number. Nothing was sent')  # never read as `no iceberg`: the order would go out as a plain limit order
        attached_sl = self.attached_leg(params, 'stopLoss')
        attached_tp = self.attached_leg(params, 'takeProfit')
        legacy = self.safe_bool(self.options, 'legacyAttachedStopLossPrice', False) and not self.safe_bool(params, 'reduceOnly', False)
        plan = {'trigger': trigger, 'stop_loss': attached_sl, 'take_profit': attached_tp}
        if legacy and (sl_price is not None or tp_price is not None) and trigger is None and percent is None and amount is None and not iceberg_given:
            if not LEGACY_WARNED:
                LEGACY_WARNED.append(True)
                logger.warning('Ouinex: options.legacyAttachedStopLossPrice is on: stopLossPrice / takeProfitPrice are the stop-loss / take-profit ATTACHED to the '
                               'position (the 0.8 meaning, not the CCXT one). It is removed in the next release: use params.stopLoss / params.takeProfit '
                               '= {"triggerPrice": p} for an attached leg, stopLossPrice / takeProfitPrice for the stop of an open position.')
            plan['route'] = 'margin'
            plan['stop_loss'] = sl_price if sl_price is not None else attached_sl
            plan['take_profit'] = tp_price if tp_price is not None else attached_tp
            return plan
        routes = []
        if trigger is not None:
            routes.append('triggerPrice')
        if percent is not None or amount is not None:
            routes.append('trailingPercent / trailingAmount')
        if sl_price is not None or tp_price is not None:
            routes.append('stopLossPrice / takeProfitPrice')
        if iceberg_given:
            routes.append('icebergAmount')
        if len(routes) > 1:
            raise InvalidOrder(self.id + ' create_order() these params are different orders and cannot be combined: ' + ', '.join(routes))
        if activation is not None and percent is None and amount is None:
            raise ArgumentsRequired(self.id + ' create_order() trailingTriggerPrice needs trailingPercent or trailingAmount')
        if percent is not None and amount is not None:
            raise InvalidOrder(self.id + ' create_order() give trailingPercent OR trailingAmount, not both (the platform takes one retracement type)')
        if len(routes) == 0:
            plan['route'] = 'margin'
            return plan
        if routes[0] != 'triggerPrice':
            if attached_sl is not None or attached_tp is not None:
                raise InvalidOrder(self.id + ' create_order() params.stopLoss / params.takeProfit (attached legs) cannot be combined with ' + routes[0])
        if routes[0] == 'icebergAmount':
            if order_type != 'limit':
                raise InvalidOrder(self.id + ' create_order() icebergAmount is for limit orders')
            plan.update({'route': 'iceberg', 'display': iceberg})
        elif routes[0] == 'triggerPrice':
            plan['route'] = 'stop'
        elif routes[0] == 'trailingPercent / trailingAmount':
            if order_type != 'market':
                raise InvalidOrder(self.id + ' create_order() a trailing stop is a market order (no limit price on a trailing stop)')
            self.check_trailing_range(percent, amount)
            plan.update({'route': 'trailing', 'percent': percent, 'distance': amount, 'activation': activation})
        else:
            if order_type != 'market':
                raise NotSupported(self.id + ' create_order() the stop of a position closes the WHOLE position at market: a limit stop-loss / take-profit does not exist '
                                   'on the platform (type must be market, no price)')
            plan.update({'route': 'protective', 'sl_price': sl_price, 'tp_price': tp_price})
        return plan

    def check_trailing_range(self, percent, distance):
        """the platform's bounds, refused locally before any request: a retracement of 0.01 to 50 percent, or a positive distance"""
        low, high = TRAILING_PERCENT_RANGE
        if percent is not None and not (low <= percent <= high):
            raise InvalidOrder(self.id + ' a trailing stop retracement is ' + str(low) + ' to ' + str(high) + ' percent, got ' + str(percent))
        if distance is not None and not distance > 0:
            raise InvalidOrder(self.id + ' a trailing stop distance must be greater than 0, got ' + str(distance))

    def twap_minutes(self, duration):
        """the `duration` argument of create_twap_order (CCXT's unit: MILLISECONDS) -> whole MINUTES, the platform's unit. Not a whole number of minutes (a multiple of 60000)
        is InvalidOrder, never rounded (rounding changes how fast the order executes). Exact text arithmetic, no float."""
        if duration is None or isinstance(duration, (bool, dict, list, tuple)):
            raise InvalidOrder(self.id + ' create_twap_order() the signature is create_twap_order(symbol, side, amount, duration_ms, params): the duration is the 4th argument, a number of '
                               'MILLISECONDS (a whole number of minutes: 300000 to 86400000), got ' + ('nothing' if duration is None else 'a ' + type(duration).__name__) + '. Nothing was sent')
        try:
            text = duration.strip() if isinstance(duration, str) else self.number_to_string(duration)
        except Exception:  # noqa: BLE001  (a value number_to_string cannot read)
            text = str(duration)
        if re.match(r'^-?[0-9]+(\.[0-9]+)?$', text) is None:
            raise InvalidOrder(self.id + ' create_twap_order() the duration must be a plain number of MILLISECONDS (no exponent), got ' + str(duration) + '. Nothing was sent')
        if not Precise.string_eq(Precise.string_mod(text, '60000'), '0'):
            raise InvalidOrder(self.id + ' create_twap_order() the duration must be a whole number of minutes, in milliseconds (a multiple of 60000), got ' + text + ' ms. Nothing was sent')
        return int(Precise.string_div(text, '60000', 0))

    def check_twap_duration(self, duration, frequency):
        """`duration` here = the MINUTES (create_twap_order converts its millisecond argument, twap_minutes): 5 to 1440 and at least 2 slices
        (duration / frequency), refused locally"""
        low, high = TWAP_MINUTES
        if duration is None or not (low <= duration <= high):
            raise InvalidOrder(self.id + ' create_twap_order() the duration is between ' + str(low) + ' and ' + str(high) + ' minutes (' + str(low * 60000) + ' to ' + str(high * 60000) + ' ms), got ' + str(duration) + ' min (' + str(duration * 60000) + ' ms)')
        step = TWAP_FREQUENCY_MINUTES[frequency]
        if duration // step < 2:
            raise InvalidOrder(self.id + ' create_twap_order() duration ' + str(duration) + ' min (' + str(duration * 60000) + ' ms) with a slice every ' + str(step) + ' min gives fewer than 2 slices: '
                               'give a duration of at least ' + str(2 * step) + ' minutes (' + str(2 * step * 60000) + ' ms) or a shorter frequency')

    # ------------------------------------------------------------------ the stop CARRIED BY a position (synthetic ids)

    def synthetic_stop_id(self, position_id, leg, price=None):
        return str(position_id) + ':' + leg + (('@' + self.number_to_string(price)) if price is not None else '')

    def parse_synthetic_stop_id(self, order_id):
        """'<position id>:sl' / ':tp' / ':sltp' / ':trail' with an optional '@<price>' (and '~<amount>' after it) -> (position id, leg, price or None, the id as given, amount or None);
        None for any other id"""
        found = SYNTHETIC_STOP_ID.match(str(order_id)) if order_id is not None else None
        if found is None:
            return None
        level = self.pinned_number(found.group('price'), order_id, 'the price after @')
        amount = self.pinned_number(found.group('amount'), order_id, 'the amount after ~')
        return found.group('pid'), found.group('leg'), level, str(order_id), amount

    def pinned_number(self, text, order_id, what):
        """a number pinned in a synthetic stop id (the level after @, the position size after ~): positive and finite, else BadRequest naming the id; None when absent"""
        if text is None:
            return None
        try:
            number = float(text)
        except ValueError:
            number = None
        if number is None or number != number or number in (float('inf'), float('-inf')) or number <= 0:
            raise BadRequest(self.id + ' malformed stop order id ' + str(order_id) + ': ' + what + ' must be a positive number (<position id>:sl@<price>~<amount>#<ms>)')
        return number

    def close_leg_of(self, row):
        """how a closed position ended, from close_reason / close_reason_code: 'sl' | 'tp' | 'liquidation' | None (closed by the client, by a new position, ...).
        Texts: 'Full close - Stop Loss', 'Full close - Take Profit'; codes MARGIN.CLOSE_REASON.<X> (matched by words)"""
        text = ((self.safe_string(row, 'close_reason') or '') + ' ' + (self.safe_string(row, 'close_reason_code') or '')).lower().replace('_', ' ').replace('.', ' ')
        if 'stop' in text and 'loss' in text:
            return 'sl'
        if 'take' in text and 'profit' in text:
            return 'tp'
        if 'liquidat' in text:
            return 'liquidation'
        return None

    def check_protective_level(self, position_side, leg, level, bid, ask, symbol, reference=None, attached=False):
        """a protective level must still be AHEAD of the market: stop-loss below the bid of a long / above the ask of a short, take-profit the opposite. The closing price
        of a long is the bid, of a short the ask; a level the market has already reached would fire at once (a stop-loss) or is meaningless (a take-profit).
        The take-profit of an OPEN position is judged against the other side, as the platform bounds it: "Take profit (x) must be at least y (ask)" for a long,
        the bid for a short. An attached leg gets its reference from check_attached_legs."""
        closing = bid if position_side == 'long' else ask
        if leg == 'tp' and not attached:
            closing = ask if position_side == 'long' else bid
        name = 'stop-loss' if leg == 'sl' else 'take-profit'
        below = (position_side == 'long') == (leg == 'sl')  # the level must be BELOW the closing price
        through = (level >= closing) if below else (level <= closing)
        if through and attached:
            where = ('the entry price ' + str(reference)) if reference is not None else ('the market (bid ' + str(bid) + ', ask ' + str(ask) + ')')
            limit = ('the ' + ('bid' if position_side == 'long' else 'ask')) if reference is None else 'it'
            raise InvalidOrder(self.id + ' create_order() the attached ' + name + ' level ' + str(level) + ' of a ' + position_side + ' entry on ' + symbol + ' is on the wrong side of ' + where + ': a ' + name +
                               ' of a ' + position_side + ' must be ' + ('below' if below else 'above') + ' ' + limit + '. Nothing was sent')
        if through:
            raise InvalidOrder(self.id + ' create_order() the ' + name + ' level ' + str(level) + ' of the ' + position_side + ' position on ' + symbol + ' is already through the market (bid ' + str(bid) +
                               ', ask ' + str(ask) + '): a ' + name + ' of a ' + position_side + ' must be ' + ('below' if below else 'above') + ' the ' +
                               ('bid' if (position_side == 'long') == (leg == 'sl') else 'ask') + '. Nothing was sent')

    def parse_position_stop(self, row, leg, market, status, level_sl=None, level_tp=None, fill=None, extra=None):
        """the CCXT order that stands for the stop of a position. `row` = the position (margin_position_id, side, amount, ...); the leg levels are level_sl / level_tp.
        id = <position id>:<leg>. Open while the level is set; closed (with `fill` = {average, filled, fee, timestamp}) when the position ended by that leg."""
        pid = self.safe_string(row, 'margin_position_id')
        position_side = self.safe_string(row, 'side')
        closing_side = 'sell' if position_side == 'buy' else 'buy'
        amount = self.safe_number(row, 'amount')
        timestamp = self.advanced_time(self.safe_string(row, 'updated_at_iso')) or self.milliseconds()
        trigger = level_sl if leg == 'sl' else (level_tp if leg == 'tp' else None)
        raw_status = {'open': 'active', 'closed': 'triggered', 'canceled': 'cancelled'}.get(status, status)
        info = self.extend(self.extend(row, {'advancedType': 'position_stop', 'leg': leg, 'positionId': pid, 'status': raw_status}), extra or {})
        order = {
            'id': self.synthetic_stop_id(pid, leg), 'clientOrderId': None, 'info': info, 'timestamp': timestamp, 'datetime': self.iso8601(timestamp),
            'lastTradeTimestamp': None, 'lastUpdateTimestamp': timestamp, 'status': status, 'symbol': market['symbol'] if market is not None else None,
            'type': 'market', 'timeInForce': None, 'postOnly': False, 'reduceOnly': True, 'side': closing_side, 'price': None, 'triggerPrice': trigger, 'stopPrice': trigger,
            'stopLossPrice': level_sl, 'takeProfitPrice': level_tp, 'amount': amount, 'filled': 0.0, 'remaining': amount, 'average': None, 'cost': None, 'trades': None, 'fee': None,
        }
        if fill is not None:
            filled = fill['filled']
            known = fill['average'] is not None and filled is not None  # a closed row without exit_price and no closing order listed: the fill is unknown, never a guess
            order.update({'status': 'closed', 'filled': filled if filled is not None else 0.0, 'remaining': 0.0, 'average': fill['average'], 'cost': fill['average'] * filled if known else None, 'fee': fill['fee'],
                          'lastTradeTimestamp': fill['timestamp'], 'lastUpdateTimestamp': fill['timestamp']})
        return self.safe_order(order, market)

    def expected_matches(self, row, expect):
        """does a list row carry every expected value? numbers within 1e-9 relative, texts equal; an expected value the row lacks is a mismatch"""
        for name, wanted in expect.items():
            got = row.get(name)
            if wanted is None:
                continue
            if isinstance(wanted, (int, float)) and not isinstance(wanted, bool):
                number = self.parse_number(got)
                if number is None or abs(number - float(wanted)) > 1e-9 * max(1.0, abs(float(wanted))):
                    return False
            elif str(got) != str(wanted):
                return False
        return True

    # ------------------------------------------------------------------ statuses and parsing

    def parse_advanced_status(self, status, reason=None, detail=None):
        """completed -> closed; cancelled -> canceled (rejected when the platform says a child order failed); every other status is an object still
        running (active, triggered, tp_triggered, sl_triggered, primary_executed, paused): open. The raw status stays in info.status.
        The platform tags the cancel a USER asks for on an iceberg or an OTO with `child_order_error` too when termination_detail says
        the user requested the cancel ('order cancel user request', any case) it is `canceled`; any other child_order_error stays `rejected`."""
        if status == 'completed':
            return 'closed'
        if status == 'cancelled':
            if reason == 'child_order_error' and not (detail is not None and 'order cancel user request' in detail.lower()):
                return 'rejected'
            return 'canceled'
        return 'open'

    def advanced_time(self, value):
        """ISO text (or epoch ms as text) of the advanced objects -> ms; None when absent or unreadable"""
        timestamp = self.parse8601(value) if isinstance(value, str) else None
        if timestamp is None and isinstance(value, str) and value.isdigit():
            timestamp = int(value)
        return timestamp

    def parse_advanced_order(self, row, kind):
        """stop_order / oco_order / oto_order / twap_order / iceberg_order / scaled_order row -> CCXT order. id = the advanced id. The object carries no
        child ids (except OTO), no fee and, for a stop, no fill: `fetch_order` reads the child order for those. info.advancedType = kind, info.status =
        the raw status, info.advancedOrderId = the id (the same key as on a child order)."""
        spec = ADVANCED[kind]
        order_id = self.safe_string(row, spec['id'])
        market = self.safe_market_custom(self.safe_string(row, 'instrument_id'), 'swap')
        status_raw = self.safe_string(row, 'status')
        status = self.parse_advanced_status(status_raw, self.safe_string(row, 'termination_reason'), self.safe_string(row, 'termination_detail'))
        timestamp = self.advanced_time(self.safe_string(row, 'created_at'))
        updated = self.advanced_time(self.safe_string(row, 'updated_at'))
        info = self.extend(row, {'advancedType': kind, 'advancedOrderId': order_id})
        order = {
            'id': order_id,
            'clientOrderId': None,
            'info': info,
            'timestamp': timestamp,
            'datetime': self.iso8601(timestamp),
            'lastTradeTimestamp': None,
            'lastUpdateTimestamp': updated,
            'status': status,
            'symbol': market['symbol'] if market is not None else None,
            'timeInForce': None,
            'postOnly': False,
            'reduceOnly': None,  # not representable: the platform has no reduce-only
            'side': self.safe_string(row, 'side'),
            'trades': None,
            'fee': None,
        }
        if kind == 'stop':
            stop_type = self.safe_string(row, 'stop_order_type')
            order.update({
                'type': 'limit' if stop_type == 'stop_limit' else 'market',
                'price': self.safe_string(row, 'limit_price') if stop_type == 'stop_limit' else None,
                'triggerPrice': self.safe_number(row, 'trigger_price'),
                'amount': self.safe_string(row, 'quantity'),
                'filled': '0',
                'stopLossPrice': self.safe_number(row, 'stop_loss'),
                'takeProfitPrice': self.safe_number(row, 'take_profit'),
            })
        elif kind == 'oco':
            tp_type = self.safe_string(row, 'tp_order_type')
            sl_type = self.safe_string(row, 'sl_order_type')
            order.update({
                'type': tp_type if tp_type == sl_type else None,
                'price': None,
                'amount': self.safe_string(row, 'quantity'),
                'filled': '0',
                'stopLossPrice': self.safe_number(row, 'sl_trigger_price'),
                'takeProfitPrice': self.safe_number(row, 'tp_trigger_price'),
            })
        elif kind == 'oto':
            primary = self.safe_string(row, 'primary_order_type')
            order.update({
                'type': primary,
                'price': self.safe_string(row, 'primary_price') if primary == 'limit' else None,
                'amount': self.safe_string(row, 'primary_quantity'),
                'filled': '0',
            })
        else:  # twap, iceberg, scaled: the object carries its own executed quantity and average price
            if kind == 'twap':
                order_type = self.safe_string(row, 'slice_order_type')
            else:
                order_type = 'limit' if (kind == 'scaled' or self.safe_string(row, 'placement_type') == 'fixed_price') else None
            average = self.safe_string(row, 'average_execution_price')
            filled = self.safe_string(row, 'executed_quantity', '0')
            has_fill = Precise.string_gt(filled, '0')
            order.update({
                'type': order_type,
                'price': self.safe_string(row, 'limit_price'),
                'amount': self.safe_string(row, 'total_quantity'),
                'filled': filled,
                'average': average if has_fill else None,
            })
        return self.safe_order(order, market)

    def order_advanced_ref(self, order):
        """(kind, id) of the advanced object that placed a margin order, from `advanced_type` / `advanced_order_id` of its info; (None, None) for a plain order"""
        info = order.get('info') or {}
        tag = self.safe_string(info, 'advanced_type')
        return ADVANCED_TAGS.get(tag), self.safe_string(info, 'advanced_order_id')

    def merge_stop_children(self, parent, children):
        """fill a stop's order structure from its child margin order(s) (`advanced_order_id` = the stop id): filled, average, cost, fee. The parent is
        `closed` only when the child order is final and filled (a triggered stop whose order is still being placed is `open`). Without a child the
        parent stays `open` and info.child_order_missing says so. `children` = parsed margin orders."""
        info = dict(parent['info'])
        info['child_order_ids'] = [c['id'] for c in children]
        if len(children) == 0:
            info['child_order_missing'] = True
            return self.safe_order(self.extend(parent, {'status': 'open', 'info': info}))
        filled = '0'
        value = '0'
        fee_cost = None
        fee_currency = None
        for c in children:
            amount = self.safe_string(c, 'filled', '0')
            filled = Precise.string_add(filled, amount)
            if c.get('average') is not None:
                value = Precise.string_add(value, Precise.string_mul(self.number_to_string(c['average']), amount))
            if c.get('fee') is not None:
                fee_cost = Precise.string_add(fee_cost or '0', self.number_to_string(c['fee']['cost']))
                fee_currency = c['fee']['currency']
        has_fill = Precise.string_gt(filled, '0')
        average = Precise.string_div(value, filled) if has_fill and Precise.string_gt(value, '0') else None
        final = [c for c in children if c['status'] != 'open']
        if len(final) == len(children):
            status = 'closed' if has_fill else children[-1]['status']
        else:
            status = 'open'
        merged = {
            'status': status,
            'filled': filled,
            'remaining': None,
            'average': average,
            'cost': value if average is not None else None,
            'lastTradeTimestamp': max([c['lastTradeTimestamp'] for c in children if c.get('lastTradeTimestamp') is not None] or [None]) if has_fill else None,
            'fee': {'cost': float(fee_cost), 'currency': fee_currency} if fee_cost is not None else None,
            'info': info,
        }
        return self.safe_order(self.extend(parent, merged))

    def match_recovered_advanced(self, rows, kind, market_id, side, quantity, t0, expect=None):
        """rows of a kind's list (newest first) -> the ONE row that can be the object lost in a network cut, else None: same instrument, side and
        quantity, created from t0 - recoveryWindow, AND every parameter that makes it THIS object (`expect`: the stop's type, trigger and limit price, the
        iceberg's display and price, the TWAP's duration and frequency...). Two candidates, or one that differs on any of them = ambiguous = None."""
        spec = ADVANCED[kind]
        window = self.safe_integer(self.options, 'recoveryWindow', 5000)
        found = {}
        for row in rows:
            if self.safe_string(row, 'instrument_id') != market_id or self.safe_string(row, 'side') != side:
                continue
            row_quantity = self.safe_number(row, spec['quantity'])
            # exactly, as decimals (the rule of match_recovered_order): a tolerance would take a neighbour on the amount grid for the lost object
            if row_quantity is None or not Precise.string_eq(self.number_to_string(row_quantity), self.number_to_string(quantity)):
                continue
            created = self.advanced_time(self.safe_string(row, 'created_at'))
            if created is None or created < t0 - window:
                continue
            if expect and not self.expected_matches(row, expect):
                continue
            found[self.safe_string(row, spec['id'])] = row
        return list(found.values())[0] if len(found) == 1 else None

    def advanced_kind_of(self, params, default=None):
        """params.advancedType ('stop', 'oco', ... or the platform's tags 'stop_order', 'oco_order', ...) -> the kind; `default` when absent"""
        value = self.safe_string_2(params, 'advancedType', 'advanced_type')
        if value is None:
            return default
        value = value.lower()
        if value in ADVANCED:
            return value
        if value in ADVANCED_TAGS:
            return ADVANCED_TAGS[value]
        raise ArgumentsRequired(self.id + ' params.advancedType must be one of ' + ', '.join(KINDS) + ' (or ' + ', '.join(ADVANCED_TAGS.keys()) + '), got ' + value)

    def is_conditional_request(self, params):
        """params.advancedType = 'conditional': the spot conditional orders (stop-loss / take-profit / OCO), which the platform has disabled"""
        return (self.safe_string_2(params, 'advancedType', 'advanced_type') or '').lower() == 'conditional'

    def is_trigger_request(self, params):
        """params.trigger (CCXT) or params.stop (Freqtrade's flag)"""
        return bool(self.safe_value_2(params, 'trigger', 'stop', False))

    # ------------------------------------------------------------------ spot conditional orders

    def parse_conditional_status(self, status):
        """waiting_entry, active, executing, queued: open; completed: closed; cancelled: canceled; rejected: rejected; unprotected: canceled (the
        platform's word for a condition that no longer protects anything)"""
        if status == 'completed':
            return 'closed'
        if status == 'cancelled':
            return 'canceled'
        if status == 'rejected':
            return 'rejected'
        if status == 'unprotected':
            return 'canceled'
        return 'open'

    def parse_conditional_order(self, row, market=None, legs=None):
        """spot conditional_orders row -> CCXT order. The platform's row carries no trigger prices: `legs` = {'stopLossPrice', 'takeProfitPrice'} of the
        request, given by create_order only. info.advancedType = 'conditional', info.conditionalType = take_profit | stop_loss | oco."""
        market = market or self.safe_market_custom(self.safe_string(row, 'instrument_id'), 'spot')
        status_raw = self.safe_string(row, 'status')
        timestamp = self.advanced_time(self.safe_string(row, 'created_at'))
        updated = self.advanced_time(self.safe_string(row, 'updated_at'))
        legs = legs or {}
        executed = self.safe_string(row, 'executed_quantity', '0')
        order = {
            'id': self.safe_string(row, 'conditional_order_id'),
            'clientOrderId': self.safe_string(row, 'client_conditional_order_id'),
            'info': self.extend(row, {'advancedType': 'conditional', 'conditionalType': self.safe_string(row, 'type')}),
            'timestamp': timestamp,
            'datetime': self.iso8601(timestamp),
            'lastTradeTimestamp': updated if Precise.string_gt(executed, '0') else None,
            'lastUpdateTimestamp': updated,
            'status': self.parse_conditional_status(status_raw),
            'symbol': market['symbol'] if market is not None else None,
            'type': None,
            'timeInForce': None,
            'postOnly': None,
            'reduceOnly': False,
            'side': self.safe_string(row, 'side'),
            'price': None,
            'amount': self.safe_string(row, 'requested_quantity'),
            'filled': executed,
            'remaining': self.safe_string(row, 'remaining_quantity'),
            'cost': None,
            'stopLossPrice': legs.get('stopLossPrice'),
            'takeProfitPrice': legs.get('takeProfitPrice'),
            'trades': None,
            'fee': None,
        }
        return self.safe_order(order, market)

    def conditional_leg(self, params, prefix, trigger_price, order_type, price):
        """ConditionalOrderLegInput of a take-profit ('takeProfit') or stop-loss ('stopLoss') leg: params.<prefix>Type (market | limit, default = the order
        type), params.<prefix>LimitPrice (limit legs; defaults to `price` of a limit order), params.priceReference (last_trade | orderbook), params.slippageBps"""
        execution = (self.safe_string(params, prefix + 'Type') or order_type).lower()
        if execution not in LEG_EXECUTIONS:
            raise InvalidOrder(self.id + ' create_order() ' + prefix + 'Type must be market or limit, got ' + execution)
        leg = {'trigger_price': float(trigger_price), 'execution_type': execution}
        if execution == 'limit':
            limit_price = self.safe_number(params, prefix + 'LimitPrice', self.parse_number(price))
            if limit_price is None:
                raise ArgumentsRequired(self.id + ' create_order() a limit ' + prefix + ' leg needs params.' + prefix + 'LimitPrice (or a price)')
            leg['limit_price'] = float(limit_price)
        reference = self.safe_string(params, 'priceReference')
        if reference is not None:
            if reference not in LEG_REFERENCES:
                raise InvalidOrder(self.id + ' create_order() priceReference must be last_trade or orderbook, got ' + reference)
            leg['price_reference'] = reference
        slippage = self.safe_integer(params, 'slippageBps')
        if slippage is not None:
            leg['slippage_bps'] = slippage
        return leg
