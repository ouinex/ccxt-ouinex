# -*- coding: utf-8 -*-
"""ADVANCED ORDERS of the platform, synchronous: the I/O half, as a mixin of the sync class (`ouinex.py`). The pure half is `advanced_base.py`.

TWO KINDS OF STOP:
  * the stop CARRIED BY A POSITION (its stop_loss / take_profit, set with update_open_margin_position; the trailing and stop PRESETS): the platform cancels it
    when the position closes. This is how a position is PROTECTED.
  * a STANDALONE stop order (create_stop_order, an OCO leg): NOT cancelled when its position closes, and with no position it OPENS one when it triggers; the platform has
    no reduce-only. It is for ENTRIES only: the connector refuses it on the closing side of an open position.

CCXT call -> platform operation:
  create_order(..., {stopLossPrice | takeProfitPrice}), closing side of an open position   update_open_margin_position (stop_loss / take_profit of the position); both
                                                     = the natural OCO. Returns a synthetic order, id <position id>:sl | :tp | :sltp
  create_order(..., {trailingPercent | trailingAmount, trailingTriggerPrice})   closing side of an open position: set_trailing_preset, id <position id>:trail
  create_order(..., {triggerPrice})                  create_stop_order stop_market / stop_limit: an ENTRY (no position, or the same side); refused on the closing side
  create_order(..., {icebergAmount})                 create_iceberg_order
  create_order(..., {stopLoss | takeProfit})         the legs ATTACHED to the position of an entry (create_margin_order)
  fetch_order / cancel_order with a synthetic id     read the position / clear that leg (cancel_order on <position id>:sl sets stop_loss null)
  fetch_order / fetch_open_orders / fetch_closed_orders / fetch_orders / cancel_order with params.trigger (or params.stop): the stop lists / stop_order / cancel_stop_order
  (spot: the spot stop orders, which are ordinary spot orders)
  create_oto_order, create_twap_order (+ pause / resume), create_iceberg_order, create_scaled_order, estimate_*_order, set_stop_preset, set_trailing_preset,
  cancel_stop_preset, cancel_trailing_preset, fetch_<kind>_order(s), cancel_<kind>_order, fetch_child_orders: exchange-specific (no unified form in CCXT).
  Spot: stop orders are spot orders (create_order triggerPrice -> stop_market / stop_limit); stopLossPrice / takeProfitPrice -> create_conditional_order (disabled).
"""

from ccxt.base.errors import (
    ArgumentsRequired, BadRequest, ExchangeError, ExchangeNotAvailable, InvalidOrder, NetworkError, NotSupported, OrderNotFound, RateLimitExceeded,
)
from ccxt.base.precise import Precise

from ccxt_ouinex.advanced_base import (
    ADVANCED, CONDITIONAL_ARGS, CONDITIONAL_CANCEL_MUTATION, CONDITIONAL_CLOSED, CONDITIONAL_FIELDS, CONDITIONAL_OPEN, ESTIMATE_ICEBERG_ARGS,
    ESTIMATE_ICEBERG_FIELDS, ESTIMATE_SCALED_ARGS, ESTIMATE_SCALED_FIELDS, ICEBERG_ARGS, ICEBERG_PLACEMENTS, KINDS, ORDER_TYPES, OTO_ARGS,
    SCALED_ARGS, SCALED_DISTRIBUTIONS, STOP_ARGS, STOP_PRESET_ARGS, STOP_PRESET_FIELDS, STOP_PRESET_TYPES, TRAILING_PRESET_ARGS,
    TRAILING_PRESET_FIELDS, TWAP_ARGS, TWAP_FREQUENCIES, TWAP_STRATEGIES, advanced_cancel_mutation, advanced_list_query, advanced_one_query, conditional_list_query,
    graphql_mutation, graphql_read, twap_control_mutation, CANCEL_STOP_PRESET_MUTATION, CANCEL_TRAILING_PRESET_MUTATION, CLOSED_POSITION_STOP_QUERY,
    POSITION_STOP_FIELDS, TRAILING_PRESETS_QUERY, UPDATE_POSITION_ARGS,
)
from ccxt_ouinex.private_base import ALL_WALLETS, CLOSED_ORDERS_QUERY, MAIN_WALLET


class OuinexAdvanced(object):
    """mixin of the sync class: needs private_graphql, pages, resolve_wallet, write_lock, fetch_positions, order_rows_of (from `ouinex.py`)"""

    # ------------------------------------------------------------------ common pieces

    def advanced_wallet(self, params, caller):
        wallet = self.resolve_wallet(params)
        if wallet == ALL_WALLETS:
            raise BadRequest(self.id + ' ' + caller + "() walletId 'all' is for reads: name ONE wallet (its id, or MAIN)")
        return wallet

    def order_leverage(self, market, params, caller):
        """params.leverage > set_leverage() > options.defaultLeverage; refused outside the instrument's bounds, mandatory (every advanced order carries one)"""
        leverage = self.safe_value(params, 'leverage')
        if leverage is None:
            leverage = self.stored_leverage(market)
        if leverage is None:
            raise ArgumentsRequired(self.id + ' ' + caller + '() needs params.leverage (or set_leverage(), or options.defaultLeverage): the leverage is mandatory on every Ouinex order')
        return int(self.checked_leverage(market, leverage, caller))

    def position_rows_of(self, market, wallet):
        """the raw open positions of ONE instrument in ONE wallet (the wallet_id is always sent: without it the platform answers MAIN only)"""
        return [r for r in self.open_position_rows(wallet) if self.safe_string(r, 'instrument_id') == market['id']]

    def allow_closing_side(self, params):
        """the explicit opt-in for TWAP, iceberg, scaled and OTO orders on the CLOSING side of an open position: params.allowClosingSide, else options.allowClosingSide (default False)"""
        value = self.safe_value(params or {}, 'allowClosingSide')
        if value is None:
            value = self.safe_value(self.options, 'allowClosingSide', False)
        return bool(value)

    def refuse_closing_side(self, market, kind, side, row, params, leg='secondary'):
        """TWAP, iceberg, scaled orders and the PRIMARY and secondary legs of an OTO on the CLOSING side of an open position are REFUSED by default: they are standalone
        orders, NOT cancelled when the position closes, and the platform has no reduce-only, so they can fill later on a flat or changed position and open or REVERSE one.
        params.allowClosingSide = True (or options.allowClosingSide = True) lets them through, the quantity still capped at the position at creation."""
        if self.safe_string(row, 'side') == side or self.allow_closing_side(params):
            return
        held = 'long' if self.safe_string(row, 'side') == 'buy' else 'short'
        what = ('the ' + side + ' ' + leg + ' leg of an OTO order') if kind == 'OTO' else ('a ' + side + ' ' + kind + ' order')
        raise InvalidOrder(self.id + ' ' + what + ' on ' + market['symbol'] + ' is on the CLOSING side of your open ' + held + ' position. It would NOT be cancelled when the position '
                           'closes, and the platform has no reduce-only: it can later fill on a flat or changed position and open or REVERSE one. Refused by default. '
                           'To close the position use close_position() or the stop of the position (params.stopLossPrice / takeProfitPrice). To accept the risk knowingly: params.allowClosingSide = True '
                           '(or options.allowClosingSide = True): the quantity is then capped at the position at creation. Nothing was sent')

    def closing_cap(self, market, side, quantity, wallet, params=None, kind=None, rows=None):
        """-> (quantity, leverage or None, capped). An order of the advanced kinds (OTO primary leg, TWAP, iceberg, scaled) placed on the CLOSING side of an open position of the
        same instrument and wallet is capped at the position AT CREATION (a larger one would flip it) and carries the position's leverage (the platform refuses another one);
        the quantity is NOT followed afterwards: if the position shrinks later, the order still works on its own quantity. No position, or the same side: unchanged.
        With `kind` (twap, iceberg, scaled) the closing side is REFUSED unless params.allowClosingSide (see refuse_closing_side); `rows` = the position rows when the caller already read them."""
        rows = rows if rows is not None else self.position_rows_of(market, wallet)
        if len(rows) != 1:
            if len(rows) > 1:
                raise InvalidOrder(self.id + ' ' + market['symbol'] + ' has ' + str(len(rows)) + ' open positions in this wallet: ambiguous, nothing was sent')
            return quantity, None, False
        row = rows[0]
        if self.safe_string(row, 'side') == side:
            return quantity, None, False
        if kind is not None:
            self.refuse_closing_side(market, kind, side, row, params)
        held = float(self.amount_to_precision(market['symbol'], self.safe_number(row, 'amount')))
        return min(quantity, held), int(self.safe_number(row, 'leverage')), quantity > held

    def checked_quantity(self, market, symbol, quantity, caller, enforce_minimum=True):
        quantity = float(self.amount_to_precision(symbol, quantity))
        if not quantity > 0:
            raise InvalidOrder(self.id + ' ' + caller + '() quantity ' + str(quantity) + ' must be above 0 (on the amount grid of ' + symbol + ')')
        minimum = market['limits']['amount']['min']
        if enforce_minimum and minimum is not None and quantity < minimum:
            raise InvalidOrder(self.id + ' ' + caller + '() quantity ' + str(quantity) + ' is below the minimum ' + str(minimum) + ' of ' + symbol)
        return quantity

    def enum_choice(self, value, allowed, name, caller):
        if value is None:
            raise ArgumentsRequired(self.id + ' ' + caller + '() ' + name + ' is missing: it must be one of ' + ', '.join(allowed))
        if str(value) not in allowed:
            raise ArgumentsRequired(self.id + ' ' + caller + '() ' + name + ' must be one of ' + ', '.join(allowed) + ', got ' + str(value))
        return str(value)

    def expected_of(self, kind, variables, inline):
        """what a lost create can be recognised by: every argument that is a field of the kind's answer (trigger and limit prices, durations, display quantity...)
        and every enum literal sent (stop type, placement, frequency...)"""
        fields = set(ADVANCED[kind]['fields'].split())
        expect = {name: value for name, value in variables.items() if name in fields and name not in ('instrument_id', 'side', 'wallet_id', 'leverage')}
        expect.update({name: literal for name, literal in inline.items() if name in fields})
        return expect

    def send_advanced_create(self, kind, root, arg_types, variables, inline, market, side, quantity, wallet, caller):
        """one create mutation. A network cut is never answered by a second send: the kind's list is read up to options.recoveryTries times for a match (same instrument, side, quantity, created from
        t0 - 5 s, AND the same type, trigger / limit prices, durations... : `expected_of`, and only one such), returned with info.recovered = true; otherwise the error
        says the state is UNKNOWN."""
        spec = ADVANCED[kind]
        query = graphql_mutation('AdvancedOrder', root, arg_types, variables, inline, spec['fields'])
        t0 = self.milliseconds()
        try:
            data = self.private_graphql('margin', query, variables, True)
        except RateLimitExceeded:
            raise  # refused before execution: nothing to look for
        except NetworkError as e:
            recovered = self.recover_advanced(kind, market, side, quantity, t0, wallet, self.expected_of(kind, variables, inline))
            if recovered is None:
                raise type(e)(str(e) + ' | the ' + kind + ' order may or may not exist (state UNKNOWN after ' + self.recovery_wording() + '): it is NEVER sent again, read ' + spec['many'] +
                              ' (fetch_' + kind + '_orders) before sending it again')
            recovered['info'] = self.extend(recovered['info'], {'recovered': True})
            self.forget_unknown_margin_currency(wallet)
            return recovered
        created = self.safe_dict(data, root)
        if created is None:
            raise ExchangeError(self.id + ' ' + caller + '() empty answer ' + self.json(data))
        self.forget_unknown_margin_currency(wallet)
        return self.parse_advanced_order(created, kind)

    def recovery_wording(self):
        tries = max(1, self.safe_integer(self.options, 'recoveryTries', 3))
        delay = self.safe_integer(self.options, 'recoveryDelay', 4000)
        if tries == 1:
            return '1 read'
        return 'up to ' + str(tries) + ' reads over about ' + str(int((tries - 1) * delay / 1000)) + ' s'

    def recover_advanced(self, kind, market, side, quantity, t0, wallet, expect=None):
        tries = max(1, self.safe_integer(self.options, 'recoveryTries', 3))
        delay = self.safe_integer(self.options, 'recoveryDelay', 4000)
        for attempt in range(0, tries):
            if attempt > 0:
                self.pause(delay)  # the venue may still be creating the order: read again, never send again
            try:
                rows = self.advanced_rows(kind, wallet, None, None, None, 1)  # newest first: one page is enough for an order created seconds ago
            except (NetworkError, ExchangeError):
                return None  # an unreadable list ends the search: the state stays unknown
            row = self.match_recovered_advanced(rows, kind, market['id'], side, quantity, t0, expect)
            if row is not None:
                return self.parse_advanced_order(row, kind)
        return None

    # ------------------------------------------------------------------ create_order, perpetual routes (called by create_order under the wallet lock)

    def create_advanced_locked(self, plan, market, order_type, order_side, quantity, price, reduce_only, wallet, params, symbol):
        route = plan['route']
        caller = 'create_order'
        if route == 'protective':
            return self.create_position_stop_locked(plan, market, order_side, quantity, wallet, symbol)
        if route == 'trailing':
            return self.create_position_trailing_locked(plan, market, order_side, quantity, wallet, symbol)
        if route == 'stop':
            return self.create_entry_stop_locked(plan, market, order_type, order_side, quantity, price, reduce_only, wallet, params, symbol)
        # iceberg: on the closing side of an open position the quantity is capped at the position (at creation) and its leverage is used
        if reduce_only:
            given = self.safe_value(params, 'leverage')
            if given is None:
                given = self.stored_leverage(market)
            if given is not None:
                self.checked_leverage(market, given, caller)  # refused BEFORE any request, the position read included
        quantity, position_leverage, capped = self.closing_cap(market, order_side, quantity, wallet, params, 'iceberg')
        if reduce_only and position_leverage is None:
            raise InvalidOrder(self.id + ' reduceOnly order on ' + symbol + ' but there is no open position to reduce on that side')
        leverage = position_leverage if position_leverage is not None else self.order_leverage(market, params, caller)
        quantity = self.checked_quantity(market, symbol, quantity, caller, position_leverage is None)
        order = self.send_iceberg(market, symbol, order_side, quantity, leverage, price, plan['display'], wallet, params)
        order['reduceOnly'] = None  # the platform has no reduce-only on an iceberg: never reported
        if position_leverage is not None:
            order['info'] = self.extend(order['info'], {'capped_to_position': capped})
        return order

    def create_entry_stop_locked(self, plan, market, order_type, order_side, quantity, price, reduce_only, wallet, params, symbol):
        """a STANDALONE stop order (create_stop_order stop_market / stop_limit): ENTRIES only. It is not cancelled when a position closes and, with no
        position, it opens one when it triggers; the platform has no reduce-only. So it is refused where it would act as an exit: reduceOnly, or the closing side of an
        open position of the same instrument and wallet."""
        pointer = ("to protect an open position use params.stopLossPrice / params.takeProfitPrice (the stop carried by the position, cancelled by the platform with it); "
                   "a standalone stop order is for ENTRIES")
        if reduce_only:
            raise InvalidOrder(self.id + ' create_order() triggerPrice with reduceOnly: ' + pointer + '. The platform has no reduce-only on a stop order, nothing was sent')
        rows = self.position_rows_of(market, wallet)
        for row in rows:
            if self.safe_string(row, 'side') != order_side:
                held = 'long' if self.safe_string(row, 'side') == 'buy' else 'short'
                raise InvalidOrder(self.id + ' create_order() a ' + order_side + ' stop order on ' + symbol + ' is on the CLOSING side of your open ' + held + ' position: it would NOT be cancelled '
                                   'with the position, and if it fired with no position it would OPEN one. ' + pointer)
        leverage = self.order_leverage(market, params, 'create_order')
        quantity = self.checked_quantity(market, symbol, quantity, 'create_order')
        self.check_attached_legs(symbol, order_side, order_type, price, plan['trigger'], plan.get('stop_loss'), plan.get('take_profit'))
        order = self.send_stop(plan, market, symbol, order_type, order_side, quantity, leverage, price, wallet)
        order['reduceOnly'] = None
        return order

    def check_attached_legs(self, symbol, order_side, order_type, price, trigger, sl, tp):
        """the stop-loss / take-profit ATTACHED to an ENTRY (params.stopLoss / takeProfit): a leg on the wrong side is refused
        before the send, checked here like the stop of an open position. A level priced from the BOOK: the STOP-LOSS is judged exactly as the OPEN position will be, against its CLOSING side
        (the BID for a long, the ASK for a short, with the real bid and ask); the TAKE-PROFIT against the side the entry FILLS at (the ASK for a long, the BID for a short: the connector
        checks the side and the level of the legs before it sends the entry; a take-profit equal to that
        price is refused). A market entry = the book, read now; a limit entry that is MARKETABLE (a buy at or above the ask, a sell at or
        below the bid; one book read) = the book too, a limit that rests = its own price; a stop entry = its trigger, and a stop-limit entry its limit price AS WELL (both are checked, the
        book at the trigger is not known yet). The legs are those of a position on the ORDER's side. Nothing is sent when one is wrong. Used by every path that attaches legs to an entry:
        the margin route of create_order (so create_order_with_take_profit_and_stop_loss too) and the entry stop orders; an OTO has no stop-level leg (its secondary leg is an order), so
        there is nothing to check there. No request at all when the entry carries no leg."""
        if sl is None and tp is None:
            return
        position_side = 'long' if order_side == 'buy' else 'short'
        checks = []  # (stop-loss check, take-profit check), each (bid, ask, reference): a stop price is judged against itself; a price read from the book: the stop-loss like the OPEN position (reference None: its closing side), the take-profit against the side the entry fills at
        if trigger is not None:
            t = float(self.price_to_precision(symbol, trigger))
            checks.append(((t, t, t), (t, t, t)))
        if order_type == 'limit' and price is not None:
            limit = float(self.price_to_precision(symbol, price))
            checked = ((limit, limit, limit), (limit, limit, limit))
            if trigger is None:
                try:
                    bid, ask = self.book_top(symbol)
                    bid, ask = float(bid), float(ask)
                    if (position_side == 'long' and limit >= ask) or (position_side == 'short' and limit <= bid):
                        fill = min(limit, ask) if position_side == 'long' else max(limit, bid)  # a MARKETABLE limit fills at the book: its stop-loss is judged as the open position will be, its take-profit at the fill
                        checked = ((bid, ask, None), (fill, fill, fill))
                except (NetworkError, ExchangeError):
                    pass  # no book (the read failed, or no bid / ask): the limit price alone is the reference, as before; it misses only a MARKETABLE limit whose leg sits between the book and the limit
            checks.append(checked)
        if len(checks) == 0:
            bid, ask = self.book_top(symbol)
            bid, ask = float(bid), float(ask)
            fill = ask if position_side == 'long' else bid
            checks.append(((bid, ask, None), (fill, fill, fill)))
        for sl_check, tp_check in checks:
            for leg, level, (bid, ask, reference) in (('sl', sl, sl_check), ('tp', tp, tp_check)):
                if level is not None:
                    self.check_protective_level(position_side, leg, float(self.price_to_precision(symbol, level)), bid, ask, symbol, reference, True)

    def send_stop(self, plan, market, symbol, order_type, side, quantity, leverage, price, wallet):
        variables = {'instrument_id': market['id'], 'side': side, 'quantity': quantity, 'leverage': leverage, 'wallet_id': wallet}
        variables['trigger_price'] = float(self.price_to_precision(symbol, plan['trigger']))
        if order_type == 'limit':
            variables['limit_price'] = float(self.price_to_precision(symbol, price))
        inline = {'stop_order_type': 'stop_limit' if order_type == 'limit' else 'stop_market'}
        if plan.get('stop_loss') is not None:
            variables['stop_loss'] = float(self.price_to_precision(symbol, plan['stop_loss']))
        if plan.get('take_profit') is not None:
            variables['take_profit'] = float(self.price_to_precision(symbol, plan['take_profit']))
        return self.send_advanced_create('stop', 'create_stop_order', STOP_ARGS, variables, inline, market, side, quantity, wallet, 'create_order')

    # ------------------------------------------------------------------ the stop CARRIED BY a position

    def protective_position_row(self, market, symbol, order_side, wallet):
        """the ONE open position a protective order (stop-loss, take-profit, trailing) acts on: same instrument and wallet, and the order on its CLOSING side"""
        rows = self.position_rows_of(market, wallet)
        if len(rows) == 0:
            error = InvalidOrder(self.id + ' create_order() no open position on ' + symbol + ' in wallet ' + wallet + ': stopLossPrice / takeProfitPrice / trailing set the stop of an OPEN position. '
                                 "An entry stop is params.triggerPrice; the stop of an entry is params.stopLoss / params.takeProfit = {'triggerPrice': p}. Nothing was sent")
            error.no_open_position = True  # the platform shows no position at all (its row can lag a NEW position): a caller that just opened one can wait for it
            raise error
        if len(rows) > 1:
            raise InvalidOrder(self.id + ' create_order() ' + str(len(rows)) + ' open positions on ' + symbol + ' in wallet ' + wallet + ': ambiguous, nothing was sent')
        row = rows[0]
        closing = 'sell' if self.safe_string(row, 'side') == 'buy' else 'buy'
        if order_side != closing:
            held = 'long' if self.safe_string(row, 'side') == 'buy' else 'short'
            raise InvalidOrder(self.id + ' create_order() a ' + order_side + ' order on your ' + held + ' position of ' + symbol + ' is on the ENTRY side: a protective stop is on the closing side (' +
                               closing + '). An entry with a stop attached: params.stopLoss / params.takeProfit = {"triggerPrice": p}. Nothing was sent')
        return row

    def whole_position_quantity(self, market, symbol, row, quantity):
        """the stop of a position closes the WHOLE position: a smaller quantity is NotSupported, a larger one InvalidOrder (it would be an entry that flips the position,
        the legacy meaning of stopLossPrice). Both messages name params.stopLoss, the attached stop of an ENTRY. Both errors carry `size_mismatch` = {'held', 'asked', 'stop_loss'}
        (the two sizes on the amount grid, and the stop-loss level the position carries now, None when it carries none): the position row can lag behind a partial reduction, so a caller that knows the size just changed (the Freqtrade adapter, right after an exit or a DCA fill) can read again instead of failing, and a caller whose
        size will not come can tell a position left with no stop from one whose stop stays. The sizes are compared with same_position_size, the comparison every stop read uses."""
        held = self.position_size(symbol, self.safe_number(row, 'amount'))
        asked = self.position_size(symbol, quantity)
        hint = " If you meant an ENTRY (adding to or flipping the position) with a stop attached, use params.stopLoss / params.takeProfit = {'triggerPrice': p}. Nothing was sent"
        error = None
        if not self.same_position_size(symbol, held, asked):
            if asked < held:
                error = NotSupported(self.id + ' create_order() the stop of a position closes the WHOLE position (' + str(held) + '): a protective stop for ' + str(asked) + ' does not exist on the platform.' + hint)
            else:
                error = InvalidOrder(self.id + ' create_order() a protective stop for ' + str(asked) + ' on a position of ' + str(held) + ' (the stop covers the whole position, give its amount).' + hint)
        if error is not None:
            error.size_mismatch = {'held': held, 'asked': asked, 'stop_loss': self.safe_number(row, 'stop_loss')}
            raise error
        return held

    def book_top(self, symbol):
        """(bid, ask) read from the platform NOW (the public price query): a protective level is checked against it, never against a rate the caller computed earlier"""
        ticker = self.fetch_ticker(symbol)
        bid, ask = ticker.get('bid'), ticker.get('ask')
        if bid is None or ask is None:
            raise ExchangeNotAvailable(self.id + ' no bid / ask for ' + symbol + ' (market closed?): the protective level cannot be checked against the book, nothing was sent')
        return bid, ask

    def update_position_stop(self, row, sl, tp, clear):
        """update_open_margin_position: the leverage is required (the position's own is sent: only the stop changes), `sl` / `tp` set a level, `clear` = ('stop_loss',) / ('take_profit',)
        sends an explicit null (documented: null clears, an omitted argument leaves the value unchanged). -> the platform's answer row"""
        variables = {'margin_position_id': self.safe_string(row, 'margin_position_id'), 'leverage': int(self.safe_number(row, 'leverage'))}
        if sl is not None:
            variables['stop_loss'] = sl
        if tp is not None:
            variables['take_profit'] = tp
        inline = {name: 'null' for name in clear}
        query = graphql_mutation('UpdatePositionStop', 'update_open_margin_position', UPDATE_POSITION_ARGS, variables, inline, POSITION_STOP_FIELDS)
        data = self.private_graphql('margin', query, variables, True)
        answer = self.safe_dict(data, 'update_open_margin_position')
        if answer is None:
            raise ExchangeError(self.id + ' update_open_margin_position empty answer ' + self.json(data))
        return answer

    def create_position_stop_locked(self, plan, market, order_side, quantity, wallet, symbol):
        """stopLossPrice / takeProfitPrice on the closing side of an open position -> the position's own stop_loss / take_profit (both together = the natural OCO: the first one hit
        closes the position). Returned as a synthetic order, id <position id>:sl | :tp | :sltp, `open` while set. Refused: no position, the entry side, a quantity that is not the whole
        position, a level the market has already reached (checked against the platform's book now). A network cut is read back (the position's stop), never resent."""
        row = self.protective_position_row(market, symbol, order_side, wallet)
        self.whole_position_quantity(market, symbol, row, quantity)
        position_side = 'long' if self.safe_string(row, 'side') == 'buy' else 'short'
        sl = float(self.price_to_precision(symbol, plan['sl_price'])) if plan['sl_price'] is not None else None
        tp = float(self.price_to_precision(symbol, plan['tp_price'])) if plan['tp_price'] is not None else None
        bid, ask = self.book_top(symbol)
        if sl is not None:
            self.check_protective_level(position_side, 'sl', sl, bid, ask, symbol)
        if tp is not None:
            self.check_protective_level(position_side, 'tp', tp, bid, ask, symbol)
        leg = 'sltp' if (sl is not None and tp is not None) else ('sl' if sl is not None else 'tp')
        recovered = False
        try:
            answer = self.update_position_stop(row, sl, tp, ())
        except RateLimitExceeded:
            raise
        except NetworkError as e:
            state, readable = self.reread_position(row, market, wallet)
            pid = self.safe_string(row, 'margin_position_id')
            if not readable:
                raise type(e)(str(e) + ' | the ' + leg + ' stop of position ' + pid + ' may or may not be set (state UNKNOWN, the position could not be read back): it is NEVER sent again, '
                              'read it with fetch_order(' + self.synthetic_stop_id(pid, leg) + ') before setting it again')
            if state is None:
                raise type(e)(str(e) + ' | position ' + pid + ' is no longer open (read back after the cut): the ' + leg + ' stop was not set on an open position. Nothing was resent')
            if (sl is not None and not self.same_level(state.get('stop_loss'), sl)) or (tp is not None and not self.same_level(state.get('take_profit'), tp)):
                raise type(e)(str(e) + ' | read back after the cut: the ' + leg + ' stop of position ' + pid + ' is NOT set (the platform shows the levels ' + str(state.get('stop_loss')) + ' / ' +
                              str(state.get('take_profit')) + '). It was not resent: send it again if you still want it')
            answer, recovered = state, True
        merged = self.extend(row, answer)
        return self.parse_position_stop(merged, leg, market, 'open', sl if leg != 'tp' else None, tp if leg != 'sl' else None, extra={'recovered': True} if recovered else None)

    def reread_position(self, row, market, wallet):
        """after a network cut: -> (the open position as the platform has it now or None when it is gone, readable). Reads only; readable False = the read itself failed"""
        try:
            rows = [r for r in self.position_rows_of(market, wallet) if self.safe_string(r, 'margin_position_id') == self.safe_string(row, 'margin_position_id')]
        except (NetworkError, ExchangeError):
            return None, False
        return (rows[0] if len(rows) == 1 else None), True

    def same_level(self, a, b):
        return a is not None and b is not None and abs(float(a) - float(b)) <= 1e-9 * max(1.0, abs(float(b)))

    def position_size(self, symbol, amount):
        """a size on the market's amount grid: truncated to the amount step (amount_to_precision, the rounding of every quantity the connector sends), after the float noise of
        a sum is rounded away at 10 decimals (0.3 + 0.15 is 0.44999999999999996, which truncates to 0.44). None stays None. A symbol the connector cannot round for (unknown, or an
        amount under one step) keeps the amount at 10 decimals."""
        if amount is None:
            return None
        value = round(float(amount), 10)
        try:
            return float(self.amount_to_precision(symbol, value))
        except (BadRequest, InvalidOrder):  # BadSymbol is a BadRequest; under one step amount_to_precision refuses (InvalidOrder)
            return value

    def same_position_size(self, symbol, a, b):
        """THE one comparison of sizes for the stop of a position: equal once both are on the amount grid (position_size). Used where the stop is set (whole_position_quantity:
        may it be set for that quantity?), where a placement pinned to a size is read (read_position_stop: is it still for this position?) and by the Freqtrade adapter (does the
        platform's position have the trade's size?), so a position whose amount is off the step grid reads the same in all three (comparing the RAW amount
        within half a step while the placement truncates it would make a position off the grid read `canceled` at once). An unreadable size (None) is NOT a difference."""
        x, y = self.position_size(symbol, a), self.position_size(symbol, b)
        if x is None or y is None:
            return True
        return abs(x - y) <= 1e-9 * max(1.0, abs(y))

    def send_trailing_preset(self, position_id, trailing_percent, trailing_amount, trailing_trigger_price):
        """set_trailing_preset, the transport only (the callers hold the write lock)"""
        self.check_trailing_range(trailing_percent, trailing_amount)
        variables = {'margin_position_id': str(position_id)}
        if trailing_percent is not None:
            variables['callback_rate'] = float(trailing_percent)
        else:
            variables['callback_distance'] = float(trailing_amount)
        if trailing_trigger_price is not None:
            variables['activation_price'] = float(trailing_trigger_price)
        inline = {'retracement_type': 'percentage' if trailing_percent is not None else 'distance'}
        query = graphql_mutation('SetTrailingPreset', 'set_trailing_preset', TRAILING_PRESET_ARGS, variables, inline, TRAILING_PRESET_FIELDS)
        data = self.private_graphql('margin', query, variables, True)
        row = self.safe_dict(data, 'set_trailing_preset')
        if row is None:
            raise ExchangeError(self.id + ' set_trailing_preset() empty answer ' + self.json(data))
        return row

    def create_position_trailing_locked(self, plan, market, order_side, quantity, wallet, symbol):
        """trailingPercent / trailingAmount on the closing side of an open position -> the TRAILING PRESET of that position (set_trailing_preset): the platform moves the
        position's stop behind the best price and cancels the preset with the position. Synthetic id <position id>:trail. Whole position only, like the other position stops."""
        row = self.protective_position_row(market, symbol, order_side, wallet)
        self.whole_position_quantity(market, symbol, row, quantity)
        activation = float(self.price_to_precision(symbol, plan['activation'])) if plan['activation'] is not None else None
        distance = float(self.price_to_precision(symbol, plan['distance'])) if plan['distance'] is not None else None
        pid = self.safe_string(row, 'margin_position_id')
        t0 = self.milliseconds()
        try:
            preset = self.send_trailing_preset(pid, plan['percent'], distance, activation)
        except RateLimitExceeded:
            raise
        except NetworkError as e:
            try:  # read the presets of the position back: an active one created since t0 is the answer we lost
                presets = self.safe_list(self.private_graphql('margin', TRAILING_PRESETS_QUERY, {'p': pid}), 'trailing_presets', [])
            except (NetworkError, ExchangeError):
                raise type(e)(str(e) + ' | the trailing preset of position ' + pid + ' may or may not be set (state UNKNOWN, the presets could not be read back): it is NEVER sent again, read it with fetch_order(' +
                              self.synthetic_stop_id(pid, 'trail') + ') before setting it again')
            fresh = [p for p in presets if self.safe_string(p, 'status') in ('pending', 'active') and (self.advanced_time(self.safe_string(p, 'created_at')) or 0) >= t0 - 5000]
            if not fresh:
                raise type(e)(str(e) + ' | read back after the cut: no live trailing preset of position ' + pid + ' was created (the platform shows none). It was not resent: send it again if you still want it')
            preset = sorted(fresh, key=lambda p: self.safe_string(p, 'created_at') or '')[-1]
        order = self.parse_position_stop(row, 'trail', market, 'open', extra={'preset': preset, 'presetId': self.safe_string(preset, 'preset_id')})
        order.update({'trailingPercent': plan['percent'], 'trailingAmount': distance, 'trailingTriggerPrice': activation})
        return order

    # ------------------------------------------------------------------ reading and cancelling the stop of a position (synthetic ids)

    def find_position_row(self, pid, symbol, wallet):
        """-> (row, closed). The open positions of the wallet first, then the closed ones (newest first, the instrument filtered when `symbol` is given, at most
        options.maxPositionPages x 100, read WITHOUT a window: the platform's default window, so a position closed long ago is `not found`). OrderNotFound when neither knows the id (the wallet is the one asked for: params.walletId > options.walletId > MAIN)."""
        for row in self.open_position_rows(wallet):
            if self.safe_string(row, 'margin_position_id') == pid:
                return row, False
        market = self.market(symbol) if symbol is not None else None
        for w in self.wallets_to_read(wallet):
            variables = {'w': w}
            if market is not None:
                variables['i'] = market['id']
            rows = self.pages('margin', CLOSED_POSITION_STOP_QUERY, 'closed_margin_positions', variables, self.safe_integer(self.options, 'maxPositionPages', 10),
                              lambda chunk: any(self.safe_string(r, 'margin_position_id') == pid for r in chunk))
            for r in rows:
                if self.safe_string(r, 'margin_position_id') == pid:
                    return (r if self.safe_string(r, 'wallet_id') is not None else self.extend(r, {'wallet_id': w})), True
        raise OrderNotFound(self.id + ' fetch_order() position ' + pid + ' not found among the open positions nor the closed ones of wallet ' + wallet + ' (the wallet is params.walletId > options.walletId > MAIN)')

    def fee_to_settle_factor(self, market, row, wallet, closing=None, read=(), currency=None):
        """a fee computed from a price in the market's QUOTE currency is booked by the platform in the settlement currency: the factor is 1 when they are one unit (USD / USDT), no
        request. Else, in this order: the `cross_quote_price` of the closing order (`closing`, the rate the platform booked that fill with); the `cross_quote_price` of an order that
        opened or added to the position (`entry_cross_rate`: the platform's own rate, never rounded); the connector's FX bridge now (`fetch_quote_to_settle_rate`, an estimate from the
        platform's FX perpetuals). The rate is read on the order (or estimated by the bridge), not on the position row.
        None when none of them is available (the estimate is then unknown, never a guess). The target is `currency`, the one the fee is reported in (by default settle_currency_of
        the closing order, else of the position: the row's margin currency, else the market's settlement currency); the FX bridge converts to the market's settlement currency only,
        so it is not used when the order books in another one."""
        settle = currency if currency is not None else self.settle_currency_of(market, closing if closing is not None else row)
        if market is None or market.get('quote') is None or settle is None or self.settle_unit(market['quote']) == settle:
            return 1.0
        cross = self.safe_number(closing, 'cross_quote_price') if closing is not None else None
        if cross is not None and cross > 0:
            return cross
        cross = self.entry_cross_rate(row, wallet, read)
        if cross is not None:
            return cross
        if settle != market.get('settle'):
            return None  # the bridge gives the market's settlement currency, not the one this row books in
        try:
            bridged = self.fetch_quote_to_settle_rate(market['symbol'])
        except (NetworkError, ExchangeError):
            return None
        return bridged if bridged is not None and bridged > 0 else None

    def entry_cross_rate(self, row, wallet, read=()):
        """the `cross_quote_price` of an order that OPENED or added to the position `row` (same position id, the position's side, filled): looked for in the order rows already `read`
        (newest first), then in ONE page of the closed orders created within a minute of the position's opening. An entry that rested longer before it filled is not found that way
        (reading the whole life of the position could take many pages, each one a paced request): None, and the caller falls back on the FX bridge."""
        pid = self.safe_string(row, 'margin_position_id')
        side = self.safe_string(row, 'side')
        def rate_of(r):
            cross = self.safe_number(r, 'cross_quote_price')
            if (self.safe_string(r, 'margin_position_id') == pid and self.safe_string(r, 'side') == side and cross is not None and cross > 0
                    and Precise.string_gt(self.safe_string(r, 'executed_quantity', '0'), '0')):
                return cross
            return None
        for r in read:
            if rate_of(r) is not None:
                return rate_of(r)
        started = self.advanced_time(self.safe_string(row, 'start_ts_iso'))
        if started is None or pid is None:
            return None
        try:  # a 2-minute window: one tile
            rows = self.tiled_pages('margin', CLOSED_ORDERS_QUERY, 'closed_margin_orders', {'w': wallet}, 1, None, started - 60000, started + 60000, 'margin_order_id', 'closing_fill')
        except (NetworkError, ExchangeError):
            return None
        for r in rows:
            if rate_of(r) is not None:
                return rate_of(r)
        return None

    def closing_fill(self, row, market, wallet):
        """how the position was closed by its stop: the closing order(s) of the position (same position id, closing side, filled) read from the closed orders from one minute before the
        position ended (up to 10 minutes after it: a closing order is booked at the moment the position ends; one window, read fully, never cut early because the fills and fees are summed), newest first and only up to the amount of the closed row (an earlier partial exit of the position is not the stop's); fee as delivered (a stop that fires is listed, with its fee). A listed closing order WITHOUT fee_amount on a product class whose taker rate
        is above 0 (see SWAP_FEE_BY_CLASS) is an ESTIMATE (rate x filled x average, converted to the settlement currency when the product is quoted in another one: the closing
        order's `cross_quote_price`, else the entry order's, else the FX bridge, see fee_to_settle_factor; info.fee_estimated True), never a known 0. On a class whose rate is 0 it is a known 0
        (spread only, no commission). When no closing order is listed, the fill is the closed position's own exit_price and amount and the fee is ESTIMATED the same
        way, only when the rate is known; otherwise the fee is None (never a 0 guess). The fee is in the currency the closing order was booked in (its margin_currency_id, USDT shown as USD;
        with no closing order listed, that of another order of the position already read), else the market's settlement currency (settle_currency_of)."""
        pid = self.safe_string(row, 'margin_position_id')
        closing_side = 'sell' if self.safe_string(row, 'side') == 'buy' else 'buy'
        ended = self.advanced_time(self.safe_string(row, 'end_ts_iso')) or self.milliseconds()
        rate = market.get('taker') if market is not None else None
        def mine(r):
            return (self.safe_string(r, 'margin_position_id') == pid and self.safe_string(r, 'side') == closing_side
                    and Precise.string_gt(self.safe_string(r, 'executed_quantity', '0'), '0'))
        try:
            read = self.order_rows_of(True, wallet, None, ended - 60000, 'closing_fill', ended + 600000)  # one narrow window read fully, NO early stop: the fills and fees are summed below
        except (NetworkError, ExchangeError):
            read = []
        found = [r for r in read if mine(r)]
        closed = self.safe_string(row, 'amount')  # what the final close took: a partial close before it writes its own row and leaves the rest in this one
        if len(found) > 1 and closed is not None and Precise.string_gt(closed, '0'):
            # newest first, and only up to that amount: a PARTIAL exit of the same position shortly before (its own filled order on the closing side, within the minute read) is
            # NOT part of what the stop closed. Counting it made the stop's fill larger than what was left and its price a mix of both (a Freqtrade trade booked twice for it)
            found = sorted(found, key=lambda r: self.parse8601(self.safe_string(r, 'created_at_iso')) or 0, reverse=True)
            kept, total = [], '0'
            for r in found:
                if Precise.string_ge(total, closed):
                    break
                kept.append(r)
                total = Precise.string_add(total, self.safe_string(r, 'executed_quantity', '0'))
            found = kept
        booked = found[0] if found else next((r for r in read if self.safe_string(r, 'margin_position_id') == pid), row)
        currency = self.settle_currency_of(market, booked)  # the closing order's margin currency, else another order of the position's (the closed-position row carries none), else the market's
        if found:
            orders = [self.parse_order(r, market, True) for r in found]
            filled = sum(float(o['filled']) for o in orders)
            value = sum(float(o['filled']) * float(o['average']) for o in orders if o.get('average') is not None)
            if filled > 0 and value > 0:
                cost = 0.0
                known = True
                estimated = False
                for r, o in zip(found, orders):
                    delivered = self.safe_number(r, 'fee_amount')
                    if delivered is not None:
                        cost += float(delivered)
                    elif rate is not None and float(rate) == 0:
                        pass  # a class with no fee (rate 0, see the docstring): a known 0
                    else:
                        factor = self.fee_to_settle_factor(market, row, wallet, r, read, currency) if (rate is not None and o.get('average') is not None) else None
                        if factor is None:
                            known = False  # no rate (or no conversion rate): unknown
                        else:
                            cost += float(rate) * float(o['filled']) * float(o['average']) * factor
                            estimated = True
                fee = {'currency': currency, 'cost': cost} if known else None
                return {'filled': filled, 'average': value / filled, 'fee': fee, 'timestamp': max([o['lastTradeTimestamp'] or o['timestamp'] for o in orders]), 'orders': [o['id'] for o in orders],
                        'estimated': estimated}
        exit_price = self.safe_number(row, 'exit_price')
        amount = self.safe_number(row, 'amount')
        fee = None  # never a guess: an estimate only from a KNOWN rate of the market's product class and a known exit price
        if rate is not None and exit_price is not None and amount is not None:
            factor = self.fee_to_settle_factor(market, row, wallet, None, read, currency) if float(rate) > 0 else 1.0
            if factor is not None:
                fee = {'currency': currency, 'cost': float(rate) * exit_price * amount * factor}
        return {'filled': amount, 'average': exit_price, 'fee': fee, 'timestamp': ended, 'orders': [], 'estimated': fee is not None}

    def read_position_stop(self, synthetic, symbol, params):
        """-> (order, context). The state of a position's stop, from the position itself: open and the level still set = `open`; level cleared, or replaced by another one when the id is
        pinned (<id>:sl@<price>) = `canceled`; pinned to a SIZE too (<id>:sl@<price>~<amount>) and the open position's amount is no longer that size on the amount grid (same_position_size; an entry fill,
        DCA) = `canceled` as well, nothing cleared (the platform's stop stays where it is, covering the new size, until the caller sets it again); position closed by that leg
        (close_reason) = `closed` with the closing fill, whatever its size; closed otherwise = `canceled` (the platform cancels the stop with the position). :trail reads the
        position's trailing preset."""
        pid, leg, pinned, raw_id, pinned_amount = synthetic
        wallet = self.resolve_wallet(params)
        row, closed = self.find_position_row(pid, symbol, wallet)
        market = self.safe_market_custom(self.safe_string(row, 'instrument_id'), 'swap')
        row_wallet = self.safe_string(row, 'wallet_id') or (wallet if wallet != 'all' else MAIN_WALLET)
        sl, tp = self.safe_number(row, 'stop_loss'), self.safe_number(row, 'take_profit')
        levels = {'sl': (sl, None), 'tp': (None, tp), 'sltp': (sl, tp), 'trail': (None, None)}[leg]
        context = {'row': row, 'closed': closed, 'wallet': row_wallet, 'market': market, 'leg': leg, 'preset': None}
        if leg == 'trail':
            presets = self.safe_list(self.private_graphql('margin', TRAILING_PRESETS_QUERY, {'p': pid}), 'trailing_presets', [])
            presets = sorted(presets, key=lambda r: self.safe_string(r, 'created_at') or '')
            context['preset'] = presets[-1] if presets else None
            if context['preset'] is None:
                raise OrderNotFound(self.id + ' fetch_order() position ' + pid + ' has no trailing preset')
            alive = self.safe_string(context['preset'], 'status') in ('pending', 'active')
            extra = {'preset': context['preset'], 'presetId': self.safe_string(context['preset'], 'preset_id')}
        else:
            alive = (sl is not None if leg == 'sl' else (tp is not None if leg == 'tp' else (sl is not None or tp is not None)))
            if pinned is not None and leg in ('sl', 'tp'):
                level = sl if leg == 'sl' else tp
                alive = alive and self.same_level(level, pinned)
            extra = {}
            held = self.safe_number(row, 'amount')
            if alive and not closed and pinned is not None and pinned_amount is not None and not self.same_position_size(market.get('symbol') if market is not None else None, held, pinned_amount):
                alive = False  # set for another size: that placement is gone (the open position is the only one compared, a closed one keeps its `closed`)
                extra = {'size_changed': True, 'pinned_amount': pinned_amount, 'position_amount': held}  # position_amount: the open position's size now, in contracts
        if not closed:
            order = self.parse_position_stop(row, leg, market, 'open' if alive else 'canceled', levels[0], levels[1], extra=extra)
            return self.pin_synthetic_id(order, raw_id if pinned is not None else None), context
        by = self.close_leg_of(row)
        hit = {'sl': by == 'sl', 'tp': by == 'tp', 'sltp': by in ('sl', 'tp'), 'trail': by == 'sl' and (alive or self.trailing_preset_fired(context['preset'], row))}[leg]
        if hit and (pinned is None or leg not in ('sl', 'tp') or levels[0 if leg == 'sl' else 1] is None or self.same_level(levels[0 if leg == 'sl' else 1], pinned)):
            fill = self.closing_fill(row, market, row_wallet)
            extra = self.extend(extra, {'triggeredLeg': {'sl': 'stop_loss', 'tp': 'take_profit', 'sltp': 'stop_loss' if by == 'sl' else 'take_profit', 'trail': 'trailing'}[leg],
                                        'close_reason': self.safe_string(row, 'close_reason'), 'closing_order_ids': fill['orders'], 'fee_estimated': fill['estimated']})
            order = self.parse_position_stop(row, leg, market, 'closed', levels[0], levels[1], fill=fill, extra=extra)
        else:
            order = self.parse_position_stop(row, leg, market, 'canceled', levels[0], levels[1], extra=self.extend(extra, {'close_reason': self.safe_string(row, 'close_reason'),
                                                                                                                            'cancelled_with_position': True}))
        return self.pin_synthetic_id(order, raw_id if pinned is not None else None), context

    def trailing_preset_fired(self, preset, row):
        """a trailing preset that closed its position is NOT left `active`: the platform sets it to `cancelled` (like a preset cancelled with the position) within a
        second of the position's end, and the position's close_reason is 'Full close - Stop Loss'. So: a status that says it fired, or a `cancelled` stamped (updated_at, UTC) no earlier
        than a few seconds before the position ended = it fired. A preset cancelled by the user earlier keeps its own earlier stamp."""
        if preset is None:
            return False
        if self.safe_string(preset, 'status') in ('pending', 'active', 'triggered', 'completed'):
            return True
        updated, ended = self.advanced_time(self.safe_string(preset, 'updated_at')), self.advanced_time(self.safe_string(row, 'end_ts_iso'))
        return updated is not None and ended is not None and updated >= ended - 5000

    def pin_synthetic_id(self, order, raw_id):
        """an order read through a pinned id (<id>:sl@<price>) is returned under that same id, as it was given"""
        if raw_id is not None:
            order['id'] = raw_id
        return order

    def fetch_position_stop(self, order_id, symbol, params):
        synthetic = self.parse_synthetic_stop_id(order_id)
        order, _ = self.read_position_stop(synthetic, symbol, params)
        return order

    def cancel_position_stop(self, order_id, symbol, params):
        """clear that leg of the position (update_open_margin_position with an explicit null; :trail = cancel_trailing_preset). Nothing is sent when there is nothing to clear: the
        position is closed (its stop went with it), the leg is already empty, or the id is pinned to a level that was replaced since (a late cancel never clears the NEW stop), or to a
        size the position no longer has. info.cleared_levels = {'stop_loss': x, 'take_profit': y}: the level(s) the position carried when it was cleared, read under the write lock
        (what a caller restores if the order it cleared the stop for is refused)."""
        synthetic = self.parse_synthetic_stop_id(order_id)
        pid, leg, pinned, raw_id, _ = synthetic
        wallet = self.resolve_wallet(params)
        if wallet == ALL_WALLETS:
            raise BadRequest(self.id + " cancel_order() walletId 'all' is for reads: name ONE wallet (its id, or MAIN) to clear the stop of position " + pid + '. Nothing was sent')
        with self.write_lock(wallet):
            order, context = self.read_position_stop(synthetic, symbol, params)
            if context['closed'] or order['status'] != 'open':
                return order
            row = context['row']
            if leg == 'trail':
                cancelled = self.private_graphql('margin', CANCEL_TRAILING_PRESET_MUTATION, {'i': self.safe_string(context['preset'], 'preset_id')}, True)
                if cancelled.get('cancel_trailing_preset') is False:
                    raise InvalidOrder(self.id + ' cancel_trailing_preset() the platform answered false for ' + self.safe_string(context['preset'], 'preset_id') + ': read it with fetch_order(' + str(order_id) + ')')
                answer = row
                levels = {}
            else:
                clear = {'sl': ('stop_loss',), 'tp': ('take_profit',), 'sltp': ('stop_loss', 'take_profit')}[leg]
                levels = {name: self.safe_number(row, name) for name in clear if self.safe_number(row, name) is not None}  # read BEFORE the clear
                answer = self.extend(row, self.update_position_stop(row, None, None, clear))
            return self.pin_synthetic_id(self.parse_position_stop(answer, leg, context['market'], 'canceled', None, None, extra={'cleared': True, 'cleared_levels': levels}),
                                         raw_id if pinned is not None else None)

    # ------------------------------------------------------------------ explicit creators (exchange-specific)

    def send_iceberg(self, market, symbol, side, quantity, leverage, price, display, wallet, params):
        placement = (self.safe_string(params, 'placementType') or 'fixed_price').lower()
        self.enum_choice(placement, ICEBERG_PLACEMENTS, 'params.placementType', 'create_iceberg_order')
        variables = {'instrument_id': market['id'], 'side': side, 'leverage': leverage, 'total_quantity': quantity, 'wallet_id': wallet}
        slices = self.safe_integer(params, 'numberOfSlices')
        if display is not None and slices is not None:
            raise InvalidOrder(self.id + ' create_iceberg_order() give the displayed amount OR numberOfSlices, not both')
        if display is None and slices is None:
            raise ArgumentsRequired(self.id + ' create_iceberg_order() needs the displayed amount (params.icebergAmount / displayAmount) or params.numberOfSlices')
        if display is not None:
            display = float(self.amount_to_precision(symbol, display))
            if display <= 0 or display > quantity:
                raise InvalidOrder(self.id + ' create_iceberg_order() the displayed amount ' + str(display) + ' must be greater than 0 and not above the total ' + str(quantity))
            variables['display_quantity'] = display
        else:
            if slices < 2:
                raise InvalidOrder(self.id + ' create_iceberg_order() numberOfSlices must be at least 2, got ' + str(slices))
            variables['number_of_slices'] = slices
        if placement == 'fixed_price':
            if price is None:
                raise ArgumentsRequired(self.id + ' create_iceberg_order() a fixed_price iceberg needs a limit price')
            variables['limit_price'] = float(self.price_to_precision(symbol, price))
        return self.send_advanced_create('iceberg', 'create_iceberg_order', ICEBERG_ARGS, variables, {'placement_type': placement}, market, side, quantity,
                                         wallet, 'create_iceberg_order')

    def swap_market(self, symbol, caller):
        self.load_markets()
        market = self.market(symbol)
        if not market['swap']:
            raise NotSupported(self.id + ' ' + caller + '() is for perpetual (swap) markets')
        return market

    def create_oco_order(self, symbol, side, amount, takeProfitPrice, stopLossPrice, params={}):
        """the natural OCO of a position: its take-profit AND its stop-loss, the first one hit closes the position and the platform cancels the other with it. It is
        create_order with both stopLossPrice and takeProfitPrice, so it needs an open position on the opposite side (InvalidOrder otherwise), the amount must be the whole position
        and both levels must still be ahead of the market. It is NOT the platform's create_oco_order operation: that one makes two STANDALONE orders, which the platform does not
        cancel with the position and which open one when they trigger: the connector never sends it."""
        self.swap_market(symbol, 'create_oco_order')
        return self.create_order(symbol, 'market', side, amount, None, self.extend(params, {'takeProfitPrice': takeProfitPrice, 'stopLossPrice': stopLossPrice}))

    def create_iceberg_order(self, symbol, side, amount, price=None, params={}):
        """iceberg: only a slice shows at a time (create_iceberg_order). params.icebergAmount (= displayAmount) OR params.numberOfSlices;
        params.placementType 'fixed_price' (default, at `price`) or 'chase_taker'"""
        self.swap_market(symbol, 'create_iceberg_order')
        display = self.safe_number_2(params, 'icebergAmount', 'displayAmount')
        if display is None and self.safe_integer(params, 'numberOfSlices') is None:
            raise ArgumentsRequired(self.id + ' create_iceberg_order() needs params.icebergAmount (displayed amount) or params.numberOfSlices')
        wallet = self.advanced_wallet(params, 'create_iceberg_order')
        market = self.market(symbol)
        quantity = float(amount)
        with self.write_lock(wallet):
            side = side.lower()
            quantity, position_leverage, capped = self.closing_cap(market, side, quantity, wallet, params, 'iceberg')
            leverage = position_leverage if position_leverage is not None else self.order_leverage(market, params, 'create_iceberg_order')
            quantity = self.checked_quantity(market, symbol, quantity, 'create_iceberg_order')
            order = self.send_iceberg(market, symbol, side, quantity, leverage, price, display, wallet, params)
            if position_leverage is not None:
                order['info'] = self.extend(order['info'], {'capped_to_position': capped})
            return order

    def create_oto_order(self, symbol, side, primaryType, primaryAmount, primaryPrice, secondarySide, secondaryType, secondaryAmount, secondaryPrice, params={}):
        """OTO: a secondary order placed once the primary has filled (create_oto_order). Both legs are market or limit (a secondary leg cannot be a stop);
        a limit leg needs its price. The leverage is params.leverage > set_leverage() > options.defaultLeverage."""
        market = self.swap_market(symbol, 'create_oto_order')
        wallet = self.advanced_wallet(params, 'create_oto_order')
        primary_type = self.enum_choice(str(primaryType).lower(), ORDER_TYPES, 'primaryType', 'create_oto_order')
        secondary_type = self.enum_choice(str(secondaryType).lower(), ORDER_TYPES, 'secondaryType', 'create_oto_order')
        side = side.lower()
        secondary_side = secondarySide.lower()
        for value, name in ((side, 'side'), (secondary_side, 'secondarySide')):
            self.enum_choice(value, ('buy', 'sell'), name, 'create_oto_order')
        if (primary_type == 'limit' and primaryPrice is None) or (secondary_type == 'limit' and secondaryPrice is None):
            raise ArgumentsRequired(self.id + ' create_oto_order() a limit leg needs its price')
        with self.write_lock(wallet):
            rows = self.position_rows_of(market, wallet)
            if len(rows) == 1:  # either leg on the closing side of an open position: refused by default (the OTO survives the position; its primary can fill later on a flat or changed one)
                self.refuse_closing_side(market, 'OTO', side, rows[0], params, 'primary')
                self.refuse_closing_side(market, 'OTO', secondary_side, rows[0], params)
            primary_quantity, position_leverage, capped = self.closing_cap(market, side, float(primaryAmount), wallet, rows=rows)  # the primary leg on the closing side of a position: capped at it
            leverage = position_leverage if position_leverage is not None else self.order_leverage(market, params, 'create_oto_order')
            variables = {'instrument_id': market['id'], 'side': side, 'leverage': leverage, 'wallet_id': wallet, 'secondary_side': secondary_side,
                         'primary_quantity': self.checked_quantity(market, symbol, primary_quantity, 'create_oto_order', position_leverage is None),
                         'secondary_quantity': self.checked_quantity(market, symbol, float(secondaryAmount), 'create_oto_order')}
            if secondary_side != side and variables['secondary_quantity'] > variables['primary_quantity']:
                raise InvalidOrder(self.id + ' create_oto_order() the secondary (closing) leg ' + str(variables['secondary_quantity']) + ' is larger than the primary ' +
                                   str(variables['primary_quantity']) + ': it would flip the position the primary opens. Nothing was sent')
            if primary_type == 'limit':
                variables['primary_price'] = float(self.price_to_precision(symbol, primaryPrice))
            if secondary_type == 'limit':
                variables['secondary_price'] = float(self.price_to_precision(symbol, secondaryPrice))
            inline = {'primary_order_type': primary_type, 'secondary_order_type': secondary_type}
            order = self.send_advanced_create('oto', 'create_oto_order', OTO_ARGS, variables, inline, market, side, variables['primary_quantity'], wallet,
                                              'create_oto_order')
            if position_leverage is not None:
                order['info'] = self.extend(order['info'], {'capped_to_position': capped})
            return order

    def twap_frequency(self, value):
        """5, '5', 'MIN_5' -> 'MIN_5'"""
        if value is None:
            return self.enum_choice(None, TWAP_FREQUENCIES, 'params.frequency', 'create_twap_order')
        text = str(value).upper()
        if text.isdigit():
            text = 'MIN_' + text
        return self.enum_choice(text, TWAP_FREQUENCIES, 'params.frequency', 'create_twap_order')

    def create_twap_order(self, symbol, side, amount, duration, params={}):
        """TWAP: the amount is split into slices executed at a fixed frequency over a duration (create_twap_order). CCXT's unified signature: `duration` is in MILLISECONDS.
        The platform takes whole minutes (5 to 1440, at least 2 slices), so a duration that is not a whole number of minutes
        (a multiple of 60000) is refused with InvalidOrder, never rounded; 300000 to 86400000.
        Required, no default is guessed: params.frequency (minutes 1, 3, 5, 10, 15, 20, 30, or 'MIN_5'), params.executionStrategy ('uniform' | 'randomized'),
        params.sliceType ('market' | 'limit'). Optional: params.limitPrice (limit slices), params.priceTolerancePercent."""
        if self.safe_value(params, 'duration') is not None:
            raise InvalidOrder(self.id + ' create_twap_order() params.duration is no longer read: give the duration as the 4th ARGUMENT, in MILLISECONDS, a whole number of minutes '
                               '(create_twap_order(symbol, side, amount, duration, params): 60 minutes = 3600000). Nothing was sent')
        duration = self.twap_minutes(duration)  # first: the old call form (a dict as 4th argument) must say what the signature is, not fail on another argument
        market = self.swap_market(symbol, 'create_twap_order')
        wallet = self.advanced_wallet(params, 'create_twap_order')
        frequency = self.twap_frequency(self.safe_value(params, 'frequency'))
        strategy = self.enum_choice(self.safe_string(params, 'executionStrategy'), TWAP_STRATEGIES, 'params.executionStrategy', 'create_twap_order')
        slice_type = self.enum_choice(self.safe_string(params, 'sliceType'), ORDER_TYPES, 'params.sliceType', 'create_twap_order')
        self.check_twap_duration(duration, frequency)
        limit_price = self.safe_number(params, 'limitPrice')
        if slice_type == 'limit' and limit_price is None:
            raise ArgumentsRequired(self.id + ' create_twap_order() limit slices need params.limitPrice')
        with self.write_lock(wallet):
            quantity, position_leverage, capped = self.closing_cap(market, side.lower(), float(amount), wallet, params, 'twap')
            leverage = position_leverage if position_leverage is not None else self.order_leverage(market, params, 'create_twap_order')
            quantity = self.checked_quantity(market, symbol, quantity, 'create_twap_order', position_leverage is None)
            variables = {'instrument_id': market['id'], 'side': side.lower(), 'leverage': leverage, 'total_quantity': quantity, 'duration': duration,
                         'wallet_id': wallet}
            if limit_price is not None:
                variables['limit_price'] = float(self.price_to_precision(symbol, limit_price))
            tolerance = self.safe_number(params, 'priceTolerancePercent')
            if tolerance is not None:
                variables['price_tolerance_percent'] = tolerance
            inline = {'frequency': frequency, 'execution_strategy': strategy, 'slice_order_type': slice_type}
            order = self.send_advanced_create('twap', 'create_twap_order', TWAP_ARGS, variables, inline, market, variables['side'], quantity, wallet,
                                              'create_twap_order')
            if position_leverage is not None:
                order['info'] = self.extend(order['info'], {'capped_to_position': capped})
            return order

    def twap_control(self, root, id, symbol, params):
        self.load_markets()
        with self.write_lock(self.resolve_wallet(params)):
            data = self.private_graphql('margin', twap_control_mutation(root), {'i': str(id)}, True)
        if data.get(root) is False:
            raise InvalidOrder(self.id + ' ' + root + '() the platform answered false for TWAP order ' + str(id) + ' (not in the right state: read it with fetch_twap_order)')
        return self.safe_order({'id': str(id), 'symbol': symbol, 'info': self.extend(data, {'advancedType': 'twap', 'advancedOrderId': str(id)})})

    def pause_twap_order(self, id, symbol=None, params={}):
        """pause an active TWAP order (pause_twap_order)"""
        return self.twap_control('pause_twap_order', id, symbol, params)

    def resume_twap_order(self, id, symbol=None, params={}):
        """resume a paused TWAP order (resume_twap_order)"""
        return self.twap_control('resume_twap_order', id, symbol, params)

    def create_scaled_order(self, symbol, side, amount, numberOfOrders, priceRangeStart, priceRangeEnd, params={}):
        """scaled: several limit orders spread across a price range (create_scaled_order). The slices are params.slicesConfig = [{index, price, rate, amount}]
        (the shape estimate_scaled_order returns), or built here by estimate_scaled_order when params.distribution ('flat' | 'increasing' | 'decreasing')
        is given (params.variance optional)."""
        market = self.swap_market(symbol, 'create_scaled_order')
        wallet = self.advanced_wallet(params, 'create_scaled_order')
        own_slices = self.safe_list(params, 'slicesConfig')
        if own_slices is None and self.safe_string(params, 'distribution') is None:
            raise ArgumentsRequired(self.id + ' create_scaled_order() needs params.slicesConfig (see estimate_scaled_order) or params.distribution')
        with self.write_lock(wallet):
            requested = float(amount)
            quantity, position_leverage, capped = self.closing_cap(market, side.lower(), requested, wallet, params, 'scaled')
            if capped and own_slices is not None:
                raise InvalidOrder(self.id + ' create_scaled_order() ' + str(requested) + ' is larger than the open position it would reduce (' + str(quantity) +
                                   '): your own slices cannot be capped, give an amount within the position. Nothing was sent')
            slices = own_slices if own_slices is not None else self.estimate_scaled_order(symbol, quantity, numberOfOrders, priceRangeStart, priceRangeEnd, params['distribution'],
                                                                                          self.safe_integer(params, 'variance'), params)
            leverage = position_leverage if position_leverage is not None else self.order_leverage(market, params, 'create_scaled_order')
            quantity = self.checked_quantity(market, symbol, quantity, 'create_scaled_order', position_leverage is None)
            config = []
            amounts = []
            for position, s in enumerate(slices):
                try:
                    amount_text = self.amount_to_precision(symbol, s['amount'])
                    config.append({'index': int(s['index']), 'price': float(s['price']), 'rate': float(s['rate']), 'amount': float(amount_text)})
                    amounts.append(amount_text)
                except (KeyError, ValueError, TypeError) as e:
                    missing = ('the key ' + str(e) if isinstance(e, KeyError) else 'a value that is not a number')
                    raise InvalidOrder(self.id + ' create_scaled_order() slice ' + str(position + 1) + ' of params.slicesConfig is not {index, price, rate, amount}: ' + missing +
                                       ' (see estimate_scaled_order for the shape). Nothing was sent')
            summed = '0'
            for amount_text in amounts:  # exact decimal sum: three slices of 0.3 are 0.9 (a float sum gives 0.8999999999999999, and truncating it refused a right order)
                summed = Precise.string_add(summed, amount_text)
            if len(config) != int(numberOfOrders) or not Precise.string_eq(summed, self.number_to_string(quantity)):
                raise InvalidOrder(self.id + ' create_scaled_order() the ' + str(len(config)) + ' slices add up to ' + summed + ' (each rounded to the step), the order is ' + str(quantity) +
                                   ' in ' + str(int(numberOfOrders)) + ' orders: they must match. Nothing was sent')
            variables = {'instrument_id': market['id'], 'side': side.lower(), 'leverage': leverage, 'total_quantity': quantity, 'wallet_id': wallet,
                         'number_of_orders': int(numberOfOrders), 'slices_config': config,
                         'price_range_start': float(self.price_to_precision(symbol, priceRangeStart)),
                         'price_range_end': float(self.price_to_precision(symbol, priceRangeEnd))}
            order = self.send_advanced_create('scaled', 'create_scaled_order', SCALED_ARGS, variables, {}, market, variables['side'], quantity, wallet,
                                              'create_scaled_order')
            if position_leverage is not None:
                order['info'] = self.extend(order['info'], {'capped_to_position': capped})
            return order

    def estimate_read(self, root, arg_types, variables, inline, selection):
        """estimates change nothing. They are sent as a query, and once as a mutation when the
        platform answers that the query field does not exist (remembered in options.estimateAsMutation)"""
        as_mutation = self.safe_bool(self.options, 'estimateAsMutation', False)
        for attempt in (0, 1):
            if as_mutation:
                query = graphql_mutation('Estimate', root, arg_types, variables, inline, selection)
            else:
                query = graphql_read(root, arg_types, variables, inline, selection)
            try:
                return self.private_graphql('margin', query, variables, as_mutation)
            except BadRequest as e:
                if as_mutation or attempt == 1 or 'Cannot query field' not in str(e):
                    raise  # a validation error stops the request before execution: the second form cannot run twice
                as_mutation = True
                self.options['estimateAsMutation'] = True
        raise ExchangeError(self.id + ' estimate failed')

    def estimate_iceberg_order(self, symbol, amount, displayAmount=None, numberOfOrders=None, params={}):
        """what an iceberg would look like (estimate_iceberg_order): give displayAmount OR numberOfOrders, get the others rounded to the step.
        -> {'amount', 'displayAmount', 'numberOfOrders', 'info'}"""
        market = self.swap_market(symbol, 'estimate_iceberg_order')
        if (displayAmount is None) == (numberOfOrders is None):
            raise ArgumentsRequired(self.id + ' estimate_iceberg_order() give displayAmount OR numberOfOrders')
        variables = {'instrument_id': market['id'], 'total_quantity': float(amount)}
        if displayAmount is not None:
            variables['display_quantity'] = float(displayAmount)
        else:
            variables['number_of_orders'] = int(numberOfOrders)
        data = self.estimate_read('estimate_iceberg_order', ESTIMATE_ICEBERG_ARGS, variables, {}, ESTIMATE_ICEBERG_FIELDS)
        row = self.safe_dict(data, 'estimate_iceberg_order', {})
        return {'amount': self.safe_number(row, 'total_quantity'), 'displayAmount': self.safe_number(row, 'display_quantity'),
                'numberOfOrders': self.safe_integer(row, 'number_of_orders'), 'info': row}

    def estimate_scaled_order(self, symbol, amount, numberOfOrders, priceRangeStart, priceRangeEnd, distribution='flat', variance=None, params={}):
        """the slices of a scaled order (estimate_scaled_order): distribution 'flat' | 'increasing' | 'decreasing' | 'custom', variance = the steepness of
        increasing / decreasing (the platform's default). -> [{index, price, rate, amount}], the shape create_scaled_order takes as params.slicesConfig"""
        market = self.swap_market(symbol, 'estimate_scaled_order')
        distribution = self.enum_choice(str(distribution).lower(), SCALED_DISTRIBUTIONS, 'distribution', 'estimate_scaled_order')
        variables = {'instrument_id': market['id'], 'total_quantity': float(amount), 'number_of_orders': int(numberOfOrders),
                     'price_range_start': float(priceRangeStart), 'price_range_end': float(priceRangeEnd)}
        if variance is not None:
            variables['variance'] = int(variance)
        data = self.estimate_read('estimate_scaled_order', ESTIMATE_SCALED_ARGS, variables, {'distribution_type': distribution}, ESTIMATE_SCALED_FIELDS)
        rows = self.safe_list(data, 'estimate_scaled_order', [])
        return [{'index': self.safe_integer(r, 'index'), 'price': self.safe_number(r, 'price'), 'rate': self.safe_number(r, 'rate'),
                 'amount': self.safe_number(r, 'amount')} for r in rows]

    # ------------------------------------------------------------------ presets on a position

    def parse_preset(self, row, kind):
        return {'info': row, 'id': self.safe_string(row, 'preset_id'), 'type': kind, 'status': self.safe_string(row, 'status'),
                'presetType': self.safe_string(row, 'preset_type'), 'triggerPrice': self.safe_number(row, 'trigger_price'),
                'targetSlPrice': self.safe_number(row, 'target_sl_price'), 'trailingPercent': self.safe_number(row, 'callback_rate'),
                'trailingAmount': self.safe_number(row, 'callback_distance'), 'trailingTriggerPrice': self.safe_number(row, 'activation_price'),
                'actionPrice': self.safe_number(row, 'action_price'), 'isActivated': self.safe_bool(row, 'is_activated')}

    def set_stop_preset(self, positionId, presetType, triggerPrice, targetSlPrice=None, params={}):
        """set_stop_preset on an open position, replacing any existing one: 'break_even' moves the position's stop-loss to its entry price, 'stop_win'
        to targetSlPrice, once the price reaches triggerPrice. Prices are sent as given (no market is known here). -> {id, status, presetType, ...}"""
        self.load_markets()
        preset_type = self.enum_choice(str(presetType).lower(), STOP_PRESET_TYPES, 'presetType', 'set_stop_preset')
        if preset_type == 'stop_win' and targetSlPrice is None:
            raise ArgumentsRequired(self.id + ' set_stop_preset() a stop_win preset needs targetSlPrice')
        variables = {'margin_position_id': str(positionId), 'trigger_price': float(triggerPrice)}
        if targetSlPrice is not None:
            variables['target_sl_price'] = float(targetSlPrice)
        query = graphql_mutation('SetStopPreset', 'set_stop_preset', STOP_PRESET_ARGS, variables, {'preset_type': preset_type}, STOP_PRESET_FIELDS)
        with self.write_lock(self.resolve_wallet(params)):
            data = self.private_graphql('margin', query, variables, True)
        row = self.safe_dict(data, 'set_stop_preset')
        if row is None:
            raise ExchangeError(self.id + ' set_stop_preset() empty answer ' + self.json(data))
        return self.parse_preset(row, 'stop')

    def set_trailing_preset(self, positionId, trailingPercent=None, trailingAmount=None, trailingTriggerPrice=None, params={}):
        """set_trailing_preset on an open position: the position's stop-loss follows the best price by trailingPercent (0.01 to 50 percent) OR trailingAmount (price), starting
        once the price reaches trailingTriggerPrice when given. The platform cancels it with the position. Prices are sent as given. -> {id, status, trailingPercent, ...}
        (create_order with trailingPercent / trailingAmount on the closing side of the position is the same thing under a synthetic order id)"""
        self.load_markets()
        if (trailingPercent is None) == (trailingAmount is None):
            raise ArgumentsRequired(self.id + ' set_trailing_preset() give trailingPercent OR trailingAmount')
        with self.write_lock(self.resolve_wallet(params)):
            row = self.send_trailing_preset(positionId, trailingPercent, trailingAmount, trailingTriggerPrice)
        return self.parse_preset(row, 'trailing')

    def cancel_preset(self, mutation, root, kind, presetId, params):
        self.load_markets()
        with self.write_lock(self.resolve_wallet(params)):
            data = self.private_graphql('margin', mutation, {'i': str(presetId)}, True)
        if data.get(root) is False:
            raise InvalidOrder(self.id + ' ' + root + '() the platform answered false for ' + str(presetId) + ': it is probably no longer active')
        return self.safe_order({'id': str(presetId), 'status': 'canceled', 'info': self.extend(data, {'advancedType': kind + '_preset', 'presetId': str(presetId)})})

    def cancel_stop_preset(self, presetId, params={}):
        """cancel_stop_preset (the platform answers true): a break-even / stop-win preset that is still active"""
        return self.cancel_preset(CANCEL_STOP_PRESET_MUTATION, 'cancel_stop_preset', 'stop', presetId, params)

    def cancel_trailing_preset(self, presetId, params={}):
        """cancel_trailing_preset (the platform answers true)"""
        return self.cancel_preset(CANCEL_TRAILING_PRESET_MUTATION, 'cancel_trailing_preset', 'trailing', presetId, params)

    # ------------------------------------------------------------------ reading and cancelling the advanced objects

    def advanced_rows(self, kind, wallet, status, instrument_id, since, max_pages=None, stop=None, method=None):
        """raw rows of ONE wallet, newest first, one status (None = every status). `since` (ms): read from there in small tiles (tiled_pages), each tile to its end up to
        options.maxOrderPages pages; None = no window (the platform's default one)"""
        variables = {'w': wallet}
        if instrument_id is not None:
            variables['i'] = instrument_id
        pages = max_pages if max_pages is not None else self.safe_integer(self.options, 'maxOrderPages', 10)
        if since is not None:
            return self.tiled_pages('margin', advanced_list_query(kind, status), ADVANCED[kind]['many'], variables, pages, stop, since, None, ADVANCED[kind]['id'], method or 'fetch_' + kind + '_orders')
        return self.pages('margin', advanced_list_query(kind, status), ADVANCED[kind]['many'], variables, pages, stop)

    def advanced_list(self, kind, statuses, symbol, since, limit, params):
        """orders of one kind: one list query per status (the platform takes one), per wallet (walletId 'all' = every wallet), symbol filtered by the
        platform, `since` by dateRange. Newest last, de-duplicated by id. The parent objects only: a stop's fill is read by fetch_order."""
        self.load_markets()
        market = self.market(symbol) if symbol is not None else None
        by_id = {}
        for wallet in self.wallets_to_read(self.resolve_wallet(params)):
            for status in (statuses or [None]):
                rows = self.advanced_rows(kind, wallet, status, market['id'] if market is not None else None, since, None, None, 'fetch_' + kind + '_orders')
                for i in range(0, len(rows)):
                    row = rows[i] if self.safe_string(rows[i], 'wallet_id') is not None else self.extend(rows[i], {'wallet_id': wallet})
                    order = self.parse_advanced_order(row, kind)
                    if since is not None and order['timestamp'] is not None and order['timestamp'] < since:
                        continue
                    by_id[order['id']] = order
        orders = self.sort_by(list(by_id.values()), 'timestamp')
        return orders[-limit:] if limit is not None else orders

    def trigger_kinds(self, params):
        """the kinds a params.trigger list or read covers: params.advancedType, 'all' (or params.advanced = true) = the six, else the stops"""
        raw = self.safe_string_2(params, 'advancedType', 'advanced_type')
        if (raw is not None and raw.lower() == 'all') or self.safe_bool(params, 'advanced', False):
            return list(KINDS)
        return [self.advanced_kind_of(params, 'stop')]

    def open_position_stop_orders(self, symbol, since, params):
        """the stops CARRIED BY open positions, as their synthetic orders (<position id>:sl and :tp, one each when set, open): from the open positions of the wallet(s), ONE request per wallet.
        Trailing presets are not listed (they would cost a request per position): read one with fetch_order(<position id>:trail)."""
        market = self.market(symbol) if symbol is not None else None
        orders = []
        for row in self.open_position_rows(self.resolve_wallet(params)):
            if market is not None and self.safe_string(row, 'instrument_id') != market['id']:
                continue
            row_market = self.safe_market_custom(self.safe_string(row, 'instrument_id'), 'swap')
            sl, tp = self.safe_number(row, 'stop_loss'), self.safe_number(row, 'take_profit')
            for leg, level in (('sl', sl), ('tp', tp)):
                if level is None:
                    continue
                order = self.parse_position_stop(row, leg, row_market, 'open', sl if leg == 'sl' else None, tp if leg == 'tp' else None)
                if since is None or order['timestamp'] is None or order['timestamp'] >= since:
                    orders.append(order)
        return orders

    def fetch_trigger_orders(self, group, symbol, since, limit, params):
        """group 'open' | 'closed' | 'all': the statuses of each kind that belong to it. The stops carried by OPEN positions (synthetic orders) are part of the stop lists 'open' and 'all'
        (params.trigger with the default kind, or advancedType 'all'); the plain fetch_open_orders (no params.trigger) never lists them, as CCXT does for conditional orders."""
        orders = []
        kinds = self.trigger_kinds(params)
        for kind in kinds:
            statuses = None if group == 'all' else list(ADVANCED[kind][group])
            orders = self.array_concat(orders, self.advanced_list(kind, statuses, symbol, since, None, params))
        if 'stop' in kinds and group in ('open', 'all'):
            orders = self.array_concat(orders, self.open_position_stop_orders(symbol, since, params))
        orders = self.sort_by(orders, 'timestamp')
        return orders[-limit:] if limit is not None else orders

    def child_rows(self, advanced_order_id, tag, wallet, created, finished=None):
        """raw margin orders (open list, then the closed window from the creation) whose advanced_order_id is `advanced_order_id`: [(row, closed)]. There is
        no filter by advanced id on the platform's lists: the lists are read and filtered here. The closed window is read FULLY (no early stop: the children are summed
        by the caller, a stop at the first tile that holds one could cut the sum); it ends 10 minutes after `finished` (ms, the last update of an object that is over), else now."""
        def mine(row):
            return self.safe_string(row, 'advanced_order_id') == advanced_order_id and self.safe_string(row, 'advanced_type') in (None, tag)

        found = [(r, False) for r in self.order_rows_of(False, wallet) if mine(r)]
        since = (created - 60000) if created is not None else None
        until = (finished + 600000) if (finished is not None and since is not None) else None
        closed = self.order_rows_of(True, wallet, None, since, 'fetch_order', until)
        return found + [(r, True) for r in closed if mine(r)]

    def fetch_advanced_order(self, kind, id, symbol=None, params={}):
        """the advanced object by id (any status). A stop, an OCO or an OTO that has fired is completed with its child order(s): filled, average, cost, fee, read from the margin
        order lists by advanced_order_id (2 more requests or more); `closed` only once the child is final and filled. OTO: the primary order only (the secondary closes what the
        primary opened and is not the OTO's own fill); OCO: the leg that triggered."""
        self.load_markets()
        spec = ADVANCED[kind]
        data = self.private_graphql('margin', advanced_one_query(kind), {'i': str(id)})
        row = self.safe_dict(data, spec['one'])
        if row is None or self.safe_string(row, spec['id']) is None:
            raise OrderNotFound(self.id + ' fetch_' + kind + '_order() ' + spec['one'] + ' ' + str(id) + ' not found')
        order = self.parse_advanced_order(row, kind)
        fired = {'stop': ('triggered', 'completed'), 'oco': ('tp_triggered', 'sl_triggered', 'completed'), 'oto': ('primary_executed', 'completed')}
        if kind in fired and self.safe_string(row, 'status') in fired[kind]:
            wallet = self.safe_string(row, 'wallet_id') or self.resolve_wallet(params)
            if wallet == ALL_WALLETS:
                wallet = MAIN_WALLET
            children = [self.parse_order(r, None, closed) for r, closed in self.child_rows(order['id'], spec['tag'], wallet, order['timestamp'], order['lastUpdateTimestamp'] if self.safe_string(row, 'status') == 'completed' else None)]
            if kind == 'oto' and self.safe_string(row, 'primary_order_id') is not None:
                children = [c for c in children if c['id'] == self.safe_string(row, 'primary_order_id')]
            order = self.merge_stop_children(order, children)
        return order

    def cancel_advanced_order(self, kind, id, symbol=None, params={}):
        """cancel_<kind>_order (the platform answers true; an answer without the field counts as done, only an explicit false is refused). Cancelling an advanced order cancels the part that has not been sent yet.
        Read your open orders afterwards and cancel any child order that is still resting."""
        self.load_markets()
        spec = ADVANCED[kind]
        with self.write_lock(self.resolve_wallet(params)):
            data = self.private_graphql('margin', advanced_cancel_mutation(kind), {'i': str(id)}, True)
        if (data or {}).get(spec['cancel']) is False:
            raise InvalidOrder(self.id + ' ' + spec['cancel'] + '() the platform answered false for ' + str(id) + ': it is probably no longer active, read it with fetch_' + kind + '_order')
        return self.safe_order({'id': str(id), 'status': 'canceled', 'symbol': symbol, 'info': self.extend(data or {}, {'advancedType': kind, 'advancedOrderId': str(id)})})

    def fetch_child_orders(self, advancedOrderId, advancedType=None, symbol=None, since=None, limit=None, params={}):
        """the ordinary margin orders an advanced object placed (stop, OCO leg, OTO, TWAP slice, iceberg slice, scaled order): the margin order lists
        filtered by advanced_order_id (and advancedType) here, the platform has no such filter. `since` narrows the closed list by dateRange."""
        self.load_markets()
        tag = ADVANCED[self.advanced_kind_of({'advancedType': advancedType})]['tag'] if advancedType is not None else None
        orders = self.fetch_orders(symbol, since, None, self.omit(params, ['trigger', 'stop']))
        found = []
        for o in orders:
            info = o.get('info') or {}
            if self.safe_string(info, 'advanced_order_id') == str(advancedOrderId) and (tag is None or self.safe_string(info, 'advanced_type') == tag):
                found.append(o)
        return found[-limit:] if limit is not None else found

    def filter_advanced_children(self, orders, params):
        """params.advancedOrderId / params.advancedType on a margin order list: keep the children of that advanced object"""
        advanced_id = self.safe_string_2(params, 'advancedOrderId', 'advanced_order_id')
        advanced_type = self.safe_string_2(params, 'advancedType', 'advanced_type')
        if advanced_id is None and advanced_type is None:
            return orders
        tag = ADVANCED[self.advanced_kind_of({'advancedType': advanced_type})]['tag'] if advanced_type is not None else None
        result = []
        for o in orders:
            info = o.get('info') or {}
            if advanced_id is not None and self.safe_string(info, 'advanced_order_id') != advanced_id:
                continue
            if tag is not None and self.safe_string(info, 'advanced_type') != tag:
                continue
            result.append(o)
        return result

    # one trio per kind: fetch_<kind>_order, fetch_<kind>_orders (every status, or params.status), cancel_<kind>_order

    def fetch_named(self, kind, id, symbol, params):
        return self.fetch_advanced_order(kind, id, symbol, params)

    def list_named(self, kind, symbol, since, limit, params):
        status = self.safe_value(params, 'status')
        statuses = None if status is None else (list(status) if isinstance(status, (list, tuple)) else [status])
        return self.advanced_list(kind, statuses, symbol, since, limit, params)

    def fetch_stop_order(self, id, symbol=None, params={}):
        return self.fetch_named('stop', id, symbol, params)

    def fetch_stop_orders(self, symbol=None, since=None, limit=None, params={}):
        return self.list_named('stop', symbol, since, limit, params)

    def cancel_stop_order(self, id, symbol=None, params={}):
        return self.cancel_advanced_order('stop', id, symbol, params)

    def fetch_oco_order(self, id, symbol=None, params={}):
        return self.fetch_named('oco', id, symbol, params)

    def fetch_oco_orders(self, symbol=None, since=None, limit=None, params={}):
        return self.list_named('oco', symbol, since, limit, params)

    def cancel_oco_order(self, id, symbol=None, params={}):
        return self.cancel_advanced_order('oco', id, symbol, params)

    def fetch_oto_order(self, id, symbol=None, params={}):
        return self.fetch_named('oto', id, symbol, params)

    def fetch_oto_orders(self, symbol=None, since=None, limit=None, params={}):
        return self.list_named('oto', symbol, since, limit, params)

    def cancel_oto_order(self, id, symbol=None, params={}):
        return self.cancel_advanced_order('oto', id, symbol, params)

    def fetch_twap_order(self, id, symbol=None, params={}):
        return self.fetch_named('twap', id, symbol, params)

    def fetch_twap_orders(self, symbol=None, since=None, limit=None, params={}):
        return self.list_named('twap', symbol, since, limit, params)

    def cancel_twap_order(self, id, symbol=None, params={}):
        return self.cancel_advanced_order('twap', id, symbol, params)

    def fetch_iceberg_order(self, id, symbol=None, params={}):
        return self.fetch_named('iceberg', id, symbol, params)

    def fetch_iceberg_orders(self, symbol=None, since=None, limit=None, params={}):
        return self.list_named('iceberg', symbol, since, limit, params)

    def cancel_iceberg_order(self, id, symbol=None, params={}):
        return self.cancel_advanced_order('iceberg', id, symbol, params)

    def fetch_scaled_order(self, id, symbol=None, params={}):
        return self.fetch_named('scaled', id, symbol, params)

    def fetch_scaled_orders(self, symbol=None, since=None, limit=None, params={}):
        return self.list_named('scaled', symbol, since, limit, params)

    def cancel_scaled_order(self, id, symbol=None, params={}):
        return self.cancel_advanced_order('scaled', id, symbol, params)

    # ------------------------------------------------------------------ unified helpers (thin wrappers over create_order params, like CCXT's own)

    def create_stop_order(self, symbol, type, side, amount, price=None, triggerPrice=None, params={}):
        """perpetual: create_stop_order stop_market (type market) / stop_limit (type limit, price = the limit price). Spot: a stop_market / stop_limit order"""
        if triggerPrice is None:
            raise ArgumentsRequired(self.id + ' create_stop_order() requires a triggerPrice argument')
        return self.create_order(symbol, type, side, amount, price, self.extend(params, {'triggerPrice': triggerPrice}))

    def create_trigger_order(self, symbol, type, side, amount, price=None, triggerPrice=None, params={}):
        if triggerPrice is None:
            raise ArgumentsRequired(self.id + ' create_trigger_order() requires a triggerPrice argument')
        return self.create_order(symbol, type, side, amount, price, self.extend(params, {'triggerPrice': triggerPrice}))

    def create_stop_limit_order(self, symbol, side, amount, price, triggerPrice, params={}):
        if triggerPrice is None:  # without it create_order would send a plain limit order at once
            raise ArgumentsRequired(self.id + ' create_stop_limit_order() requires a triggerPrice argument')
        return self.create_order(symbol, 'limit', side, amount, price, self.extend(params, {'triggerPrice': triggerPrice}))

    def create_stop_market_order(self, symbol, side, amount, triggerPrice, params={}):
        if triggerPrice is None:  # without it create_order would send a plain market order at once
            raise ArgumentsRequired(self.id + ' create_stop_market_order() requires a triggerPrice argument')
        return self.create_order(symbol, 'market', side, amount, None, self.extend(params, {'triggerPrice': triggerPrice}))

    def create_stop_loss_order(self, symbol, type, side, amount, price=None, stopLossPrice=None, params={}):
        """the stop-loss of an open position (perpetual: params.stopLossPrice, closing side, the whole position: see create_order), market only"""
        if stopLossPrice is None:
            raise ArgumentsRequired(self.id + ' create_stop_loss_order() requires a stopLossPrice argument')
        return self.create_order(symbol, type, side, amount, price, self.extend(params, {'stopLossPrice': stopLossPrice}))

    def create_take_profit_order(self, symbol, type, side, amount, price=None, takeProfitPrice=None, params={}):
        """the take-profit of an open position (perpetual: params.takeProfitPrice, closing side, the whole position: see create_order), market only"""
        if takeProfitPrice is None:
            raise ArgumentsRequired(self.id + ' create_take_profit_order() requires a takeProfitPrice argument')
        return self.create_order(symbol, type, side, amount, price, self.extend(params, {'takeProfitPrice': takeProfitPrice}))

    def create_trailing_percent_order(self, symbol, type, side, amount, price=None, trailingPercent=None, trailingTriggerPrice=None, params={}):
        if trailingPercent is None:
            raise ArgumentsRequired(self.id + ' create_trailing_percent_order() requires a trailingPercent argument')
        extra = {'trailingPercent': trailingPercent}
        if trailingTriggerPrice is not None:
            extra['trailingTriggerPrice'] = trailingTriggerPrice
        return self.create_order(symbol, type, side, amount, price, self.extend(params, extra))

    def create_trailing_amount_order(self, symbol, type, side, amount, price=None, trailingAmount=None, trailingTriggerPrice=None, params={}):
        if trailingAmount is None:
            raise ArgumentsRequired(self.id + ' create_trailing_amount_order() requires a trailingAmount argument')
        extra = {'trailingAmount': trailingAmount}
        if trailingTriggerPrice is not None:
            extra['trailingTriggerPrice'] = trailingTriggerPrice
        return self.create_order(symbol, type, side, amount, price, self.extend(params, extra))

    def create_order_with_take_profit_and_stop_loss(self, symbol, type, side, amount, price=None, takeProfit=None, stopLoss=None, params={}):
        """an order with the take-profit / stop-loss legs ATTACHED to the position (takeProfit / stopLoss = a price, or {'triggerPrice': p}: CCXT's own base method wraps a
        dict a second time, so a dict is unwrapped here first)"""
        legs = {}
        for key, value in (('takeProfit', takeProfit), ('stopLoss', stopLoss)):
            if isinstance(value, dict):
                legs[key] = value
                value = value.get('triggerPrice')
            if key == 'takeProfit':
                takeProfit = value
            else:
                stopLoss = value
        built = self.set_take_profit_and_stop_loss_params(symbol, type, side, amount, price, takeProfit, stopLoss, self.extend(params))
        for key, value in legs.items():
            built[key] = value
        return self.create_order(symbol, type, side, amount, price, built)

    # ------------------------------------------------------------------ spot: stop orders are spot orders, conditional orders are take-profit / stop-loss / OCO

    def spot_unsupported(self, params):
        """parameters of the perpetual orders that a spot create_order would silently drop: refused"""
        for key in ('trailingPercent', 'trailingAmount', 'trailingTriggerPrice', 'icebergAmount', 'stopLoss', 'takeProfit'):
            if params.get(key) is not None:
                raise NotSupported(self.id + ' create_order() params.' + key + ' is not available on a spot market (spot: triggerPrice = a stop order, '
                                   'stopLossPrice / takeProfitPrice = a conditional order)')

    def spot_conditional_rows(self, wallet, instrument_id, statuses, stop=None):
        variables = {'w': wallet}
        if instrument_id is not None:
            variables['i'] = instrument_id
        return self.pages('spot', conditional_list_query(statuses), 'conditional_orders', variables, self.safe_integer(self.options, 'maxOrderPages', 10), stop)

    def create_spot_conditional_locked(self, market, order_type, order_side, amount, price, wallet, params, symbol, sl, tp):
        if self.safe_string(params, 'cost') is not None:
            raise InvalidOrder(self.id + ' create_order() a conditional order is sized in the base currency: no cost')
        quantity = float(self.amount_to_precision(symbol, float(amount)))
        minimum = market['limits']['amount']['min']
        if minimum is not None and quantity < minimum:
            raise InvalidOrder(self.id + ' create_order() quantity ' + str(quantity) + ' is below the minimum ' + str(minimum) + ' of ' + symbol)
        both = sl is not None and tp is not None
        client_id = self.safe_string_2(params, 'clientOrderId', 'client_order_id') or self.uuid()
        variables = {'wallet_id': wallet, 'client_conditional_order_id': client_id, 'instrument_id': market['id'], 'side': order_side, 'quantity': quantity}
        legs = {}
        if tp is not None:
            variables['take_profit'] = self.conditional_leg(params, 'takeProfit', self.price_to_precision(symbol, tp), order_type, None if both else price)
            legs['takeProfitPrice'] = float(variables['take_profit']['trigger_price'])
        if sl is not None:
            variables['stop_loss'] = self.conditional_leg(params, 'stopLoss', self.price_to_precision(symbol, sl), order_type, None if both else price)
            legs['stopLossPrice'] = float(variables['stop_loss']['trigger_price'])
        expires_at = self.safe_integer_2(params, 'expiresAt', 'expires_at')
        if expires_at is not None:
            variables['expires_at'] = self.iso8601(expires_at)
        query = graphql_mutation('CreateConditionalOrder', 'create_conditional_order', CONDITIONAL_ARGS, variables, {}, CONDITIONAL_FIELDS)
        try:
            data = self.private_graphql('spot', query, variables, True)
        except RateLimitExceeded:
            raise
        except NetworkError as e:
            recovered = self.recover_conditional(market, client_id, wallet)  # NEVER a second send
            if recovered is None:
                raise type(e)(str(e) + ' | clientOrderId ' + client_id + ': conditional order state UNKNOWN, it is NEVER sent again; read conditional_orders with '
                              "fetch_open_orders(symbol, None, None, {'trigger': True}) before sending it again")
            recovered['info'] = self.extend(recovered['info'], {'recovered': True})
            return recovered
        created = self.safe_dict(data, 'create_conditional_order')
        if created is None:
            raise ExchangeError(self.id + ' create_order() empty answer ' + self.json(data))
        return self.parse_conditional_order(created, market, legs)

    def recover_conditional(self, market, client_id, wallet):
        """after a network cut: the conditional order is looked up by its EXACT client_conditional_order_id (reads only); two matches or an unreadable list = None"""
        try:
            rows = self.spot_conditional_rows(wallet, market['id'], None, lambda chunk: any(self.safe_string(r, 'client_conditional_order_id') == client_id for r in chunk))
        except (NetworkError, ExchangeError):
            return None
        exact = [r for r in rows if self.safe_string(r, 'client_conditional_order_id') == client_id]
        return self.parse_conditional_order(exact[0], market) if len(exact) == 1 else None

    def fetch_conditional_orders_list(self, group, symbol, since, limit, params):
        market = self.market(symbol) if symbol is not None else None
        statuses = {'open': list(CONDITIONAL_OPEN), 'closed': list(CONDITIONAL_CLOSED), 'all': None}[group]
        orders = []
        for wallet in self.wallets_to_read(self.resolve_wallet(params)):
            rows = self.spot_conditional_rows(wallet, market['id'] if market is not None else None, statuses)
            for i in range(0, len(rows)):
                order = self.parse_conditional_order(rows[i])
                if since is not None and order['timestamp'] is not None and order['timestamp'] < since:
                    continue
                orders.append(order)
        orders = self.sort_by(orders, 'timestamp')
        return orders[-limit:] if limit is not None else orders

    def fetch_conditional_order(self, id, symbol, params):
        market = self.market(symbol) if symbol is not None else None
        for wallet in self.wallets_to_read(self.resolve_wallet(params)):
            rows = self.spot_conditional_rows(wallet, market['id'] if market is not None else None, None, lambda chunk: any(self.safe_string(r, 'conditional_order_id') == str(id) for r in chunk))
            for i in range(0, len(rows)):
                if self.safe_string(rows[i], 'conditional_order_id') == str(id):
                    return self.parse_conditional_order(rows[i])
        raise OrderNotFound(self.id + ' fetch_order() conditional order ' + str(id) + ' not found (there is no single-read query: the list was read)')

    def cancel_conditional_order(self, id, symbol, params):
        data = self.private_graphql('spot', CONDITIONAL_CANCEL_MUTATION, {'i': str(id)}, True)
        row = self.safe_dict(data, 'cancel_conditional_order') or {}
        return self.safe_order({'id': str(id), 'status': 'canceled', 'symbol': symbol, 'info': self.extend(row, {'advancedType': 'conditional'})})
