# Orders: send, protect, read and cancel

This guide covers trading perpetuals with `ccxt-ouinex`: market and limit orders, leverage, the two kinds of stop, closing positions,
reading orders back, the advanced order types, and what to do after a network failure. Spot differs in a few places; see the last section.
Account setup is in `account.md`, market data in `market-data.md`, exceptions in `troubleshooting.md`, options in `options.md`.

All examples assume `ex` is a connector on the demo platform (see `account.md`):

```python
import os
import ccxt_ouinex

ex = ccxt_ouinex.ouinex({'apiKey': os.environ['OUINEX_API_KEY'], 'secret': os.environ['OUINEX_API_SECRET'],
                         'options': {'walletId': 'MAIN'}})
ex.set_sandbox_mode(True)      # demo platform: start here
ex.load_markets()
```

## create_order

`create_order(symbol, type, side, amount, price=None, params={})`. `type` is `'market'` or `'limit'`; `side` is `'buy'` or `'sell'`.
A limit order needs `price`. `amount` is in base units, a multiple of the market's step, and at least its minimum.
The connector rounds `amount` and `price` to the market's precision and raises `InvalidOrder` for an amount below the minimum.
The platform keeps one position per instrument and wallet and nets orders into it: the same side adds, an opposite order reduces, and a larger one flips it.
Perpetual orders have no client order id: you identify an order by the id the platform returns.

```python
sym = 'SOL/USD:USD'
m = ex.market(sym)
print(m['limits']['amount']['min'], m['precision']['amount'], m['limits']['leverage'])
order = ex.create_order(sym, 'market', 'buy', m['limits']['amount']['min'] * 2, None, {'leverage': 3})   # order['id'], order['status']
```

`create_order` returns as soon as the platform accepts the order. Read the final state with `fetch_order(order['id'], sym)`.
A limit order rests until it fills or you cancel it. The platform lists a resting limit order without its price; the connector remembers the price you
sent for the life of the process, so a restarted program sees `price` as `None` on an order it did not create in that run.

### Parameters read from `params` on a perpetual

| Key | Type | Effect |
|---|---|---|
| `leverage` | int | Leverage of the order. Required unless `set_leverage()` or `options['defaultLeverage']` supplies one. |
| `reduceOnly` | bool | Emulated reduce-only. The amount is capped at the open position. |
| `walletId`, `accountId` | str | Wallet that carries the order: `MAIN`, an id, or a name. `wallet_id` is an alias. See `account.md`. |
| `stopLoss`, `takeProfit` | dict or number | Stop attached to an entry: `{'triggerPrice': p}`. Market only, whole position. They can travel together in the same order. |
| `stopLossPrice`, `takeProfitPrice` | number | Stop of an open position, sent on its closing side. |
| `trailingPercent`, `trailingAmount` | number | Trailing preset of an open position. Give one of the two. |
| `trailingTriggerPrice` | number | Activation price of the trailing preset. Optional. |
| `triggerPrice` (alias `stopPrice`) | number | Standalone stop order, for entries only. |
| `icebergAmount`, `numberOfSlices`, `placementType` | number, int, str | Any of the three makes the order an iceberg. |
| `allowClosingSide` | bool | Lets TWAP, iceberg, scaled and OTO orders through on the closing side of a position. |
| `timeInForce`, `postOnly` | str, bool | Only `GTC` and `False` are accepted. Anything else raises `InvalidOrder`. |
| `marginMode`, `clientOrderId` | any | Ignored on perpetuals. |

`create_order` refuses the parameters of a TWAP, a scaled order or an OTO (`frequency`, `duration`, `executionStrategy`, `sliceType`,
`priceTolerancePercent`, `slicesConfig`, `distribution`, `variance`, `numberOfOrders`, `priceRangeStart`, `priceRangeEnd`, `primaryType`,
`primaryAmount`, `primaryPrice`, `secondarySide`, `secondaryType`, `secondaryAmount`, `secondaryPrice`) with `InvalidOrder`: use the dedicated methods.
Parameters of different order kinds cannot be combined (`triggerPrice` with `stopLossPrice`, trailing with `triggerPrice`, `trailingPercent` with
`trailingAmount`, an iceberg with a trigger, attached legs with a protective stop). Each combination raises `InvalidOrder` before anything is sent.

## Leverage

Leverage is mandatory on every perpetual order, and it must be a whole number inside `market['limits']['leverage']`. Give it as `params['leverage']`, or with
`set_leverage(n, symbol)`, or as `options['defaultLeverage']`, in that order of precedence. With none, `create_order` raises `ArgumentsRequired`; a value
outside the range or not whole raises `InvalidOrder`. Nothing is sent in either case.

The connector refuses a fractional value (`2.5`), a boolean, NaN and infinity the same way. It never rounds or clamps.

`set_leverage(3, sym)` stores the value in the connector and makes no request; `fetch_leverage(sym)` returns it with `marginMode: 'cross'`.
`set_margin_mode('cross')` is accepted and does nothing; any other mode raises `NotSupported`.

The platform takes the leverage on each order and has no leverage setting of its own. Margin is cross, per wallet.
When you reduce a position, the connector sends the position's own leverage, because the platform refuses a different one.

## Stops: two different things

| | Stop of a position | Standalone stop order |
|---|---|---|
| What it is | The position's own `stop_loss` and `take_profit`, plus its trailing preset | An order with its own id |
| When the position closes | The platform cancels it with the position | It is not cancelled |
| If it triggers with no position | Nothing to trigger | It opens a new position |
| Size | The whole position, closed at market | Any size |
| Created by | `stopLossPrice`, `takeProfitPrice`, `trailingPercent`, `trailingAmount` | `triggerPrice` |

| You want to | Use |
|---|---|
| Protect an open position with a stop-loss or take-profit | `stopLossPrice` / `takeProfitPrice` on the position's closing side |
| Protect it with both (OCO) | Both together, or `create_oco_order()` |
| Trail an open position | `trailingPercent` / `trailingAmount` on its closing side |
| Open a position with a stop already attached | `params['stopLoss']` / `params['takeProfit']`, sent with the entry |
| Open or add to a position when a price is reached | A standalone stop order (`triggerPrice`) |
| Reduce or close a position | `close_position()`, a `reduceOnly` market order, or the position's own stop |

The closing side is the side that reduces the position: sell for a long, buy for a short.

### Stop of an open position

Send an order on the closing side with the whole position as the amount:

```python
pos = ex.fetch_positions([sym])[0]
closing = 'sell' if pos['side'] == 'long' else 'buy'
bid = ex.fetch_ticker(sym)['bid']
stop = ex.create_order(sym, 'market', closing, pos['contracts'], None, {'stopLossPrice': round(bid * 0.9, 2)})
print(stop['id'], stop['status'])        # '<position id>:sl', 'open'
```

Nothing is sold: the call sets the position's stop-loss. The returned order has a synthetic id, `<position id>:sl`, `:tp`, `:sltp` or `:trail`, and its
status is `open` while the stop is set. `stopLossPrice` and `takeProfitPrice` together (or `create_oco_order(sym, side, amount, takeProfitPrice,
stopLossPrice)`) set both levels in one request, id `:sltp`. The first level hit closes the position, and the platform cancels the other with it.

The connector refuses, and sends nothing, when there is no open position on that instrument in that wallet, when the order is on the entry side,
when the amount is not the whole position (`NotSupported` if smaller, `InvalidOrder` if larger), when the order type is `limit`, or when the market has
already reached the level. A long's stop-loss must be below the bid and its take-profit above the ask; a short's stop-loss must be above the ask and its
take-profit below the bid. The check uses the platform's current prices. The position's stop closes at market: there is no limit stop-loss or take-profit.

**Stop at the entry price.** `{'stopLossPrice': pos['entryPrice']}` is accepted only once the market is past your entry: for a long, the bid must be above
the entry price; for a short, the ask must be below it. If the market is still on the other side of the entry, or exactly at it, the connector raises
`InvalidOrder` (`already through the market`) and sends nothing. The position keeps its previous stop. Choose a level on the protected side of the market,
or use the `break_even` preset (see "Presets" below), which moves the stop to the entry price once the price reaches a level you choose.

**Move a stop** by sending the new level again. The platform replaces the level in place, so the position is never without a stop. An omitted leg stays as
it is. **Remove a stop** with `ex.cancel_order(stop['id'], sym)`, the synthetic id: `:sl` clears the stop-loss, `:tp` the take-profit, `:sltp` both.

**Read stops.** `fetch_order('<position id>:sl', sym)` reads the position: `open` while the level is set. Once the position has closed, it reads `closed`
(with the closing fill) if that stop closed it, and `canceled` otherwise. `fetch_open_orders(sym, None, None, {'trigger': True})` lists the stops carried by
open positions next to standalone stop orders; the plain `fetch_open_orders` never lists them. Trailing presets are not listed: read one with
`fetch_order('<position id>:trail', sym)`. `fetch_positions` also returns `stopLossPrice` and `takeProfitPrice`. `cancel_order` on a synthetic id with
`walletId: 'all'` raises `BadRequest`: name the wallet.

### Stop attached to an entry

`params['stopLoss']` and `params['takeProfit']` travel with the entry and are attached to the position it opens. The platform cancels them with the position.
Give one of them, or both in the same order:

```python
book = ex.fetch_ticker(sym)
stop_level = round(book['bid'] * 0.9, 2)       # the stop-loss of a long: below the market
target_level = round(book['ask'] * 1.1, 2)     # the take-profit of a long: above the market
ex.create_order(sym, 'market', 'buy', m['limits']['amount']['min'] * 2, None,
                {'leverage': 3, 'stopLoss': {'triggerPrice': stop_level}, 'takeProfit': {'triggerPrice': target_level}})
```

The legs are market only and cover the whole position. The connector checks them before sending. A leg on the wrong side of the entry is refused with
`InvalidOrder` and nothing is sent: a long's stop-loss must be below and its take-profit above; a short's the opposite. For a market entry, the stop-loss is compared
with the closing side of the book and the take-profit with the side the entry fills at. For a resting limit entry, both are compared with the limit price.
Attached legs on a `reduceOnly` order are refused.

### Trailing stop

Send `{'trailingPercent': 2}` (or `trailingAmount`) on the closing side with the whole position as the amount, as for a stop. `trailingPercent` is between
0.01 and 50. `trailingAmount` is a price distance above 0. `trailingTriggerPrice` sets the price at which trailing starts. This sets the position's trailing
preset and returns the id `<position id>:trail`; cancel it with `cancel_order`. A trailing preset can coexist with a position stop-loss. A stop preset and a
trailing preset refuse each other. A standalone trailing stop is refused.

### Standalone stop order (entries only)

```python
trigger = round(ex.fetch_ticker(sym)['ask'] * 1.05, 2)
entry = ex.create_order(sym, 'market', 'buy', m['limits']['amount']['min'] * 2, None, {'leverage': 3, 'triggerPrice': trigger})
ex.cancel_order(entry['id'], sym, {'trigger': True})
```

`type='market'` makes a stop-market order; `type='limit'` with a price makes a stop-limit order. The trigger direction comes from the book price at the moment
you place it. The platform accepts a standalone stop order only when it opens or increases a position: with no position, or on the same side.
On the closing side of an open position, or with `reduceOnly`, it raises `InvalidOrder` that points to `stopLossPrice`.
A resting stop order stays until it triggers or you cancel it. You cannot edit one: cancel it and create a new one. The platform has no cancel-all that covers
stops, and the connector provides none. To cancel every standalone stop order, list them and cancel each by id.

## Reduce and close

`close_position(symbol, None, {'positionId': id})` closes a position by id. Without `positionId`, it closes the single open position of that instrument in
the wallet. `reduceOnly` is emulated: the connector reads the open position in the same wallet, then sends the opposite order with the amount capped at the
position.

```python
ex.create_order(sym, 'market', 'sell', 999, None, {'reduceOnly': True})   # closes the position, never flips it
```

With no position, or an order on the same side as the position, it raises `InvalidOrder`. The cap shows in `order['info']['capped_to_position']`.
The limit of the emulation: the read and the order are two requests. If the position closes between them, for example because its stop triggers, the order opens
a position the other way. A resting `reduceOnly` limit order is not reduce-only once it is on the book: if the position closes first, it later fills as a
normal order and opens a position the other way. Use market orders to exit, or cancel resting exits as soon as the position is gone.

**A reduction that leaves a remainder.** The connector rounds the amount to the market's step and sends it. It does not check what is left. Before a partial reduction, check that both the reduced
amount and the remainder respect `market['limits']['amount']['min']` and `market['precision']['amount']`. A refusal for the quantity raises `InvalidOrder`.
To leave nothing behind, close the whole position with `close_position()`.

**Stops after a partial reduction.** The stop-loss and take-profit belong to the position, not to a quantity. After a partial reduction they stay in place,
unchanged, on the quantity that remains. To change a level, send the new level for the whole remaining position (a stop for a smaller quantity raises
`NotSupported`). After any reduction or any stop move, read the position again with `fetch_position(symbol)` and check `contracts`, `stopLossPrice` and
`takeProfitPrice`. A reduction can take a few seconds to show in that read: if `contracts` has not changed yet, read again after a second or two.

Example: move the stop to the entry price, close half, and check.

```python
import time

sym = 'SOL/USD:USD'
pos = ex.fetch_position(sym)
entry = pos['entryPrice']
closing = 'sell' if pos['side'] == 'long' else 'buy'
ex.create_order(sym, 'market', closing, pos['contracts'], None, {'stopLossPrice': entry})   # InvalidOrder if the market is not past the entry yet
half = float(ex.amount_to_precision(sym, pos['contracts'] / 2))
ex.create_order(sym, 'market', closing, half, None, {'reduceOnly': True})
expected = pos['contracts'] - half
for _ in range(10):
    now = ex.fetch_position(sym)
    if abs(now['contracts'] - expected) < 1e-9:
        break
    time.sleep(1)
else:
    raise RuntimeError('the reduction is not visible yet: read the position again before you act')
print(now['contracts'], now['stopLossPrice'], now['takeProfitPrice'])    # the stop is still at the entry price
```

## Read orders

`fetch_order(id, symbol)` reads one order, any age, any wallet, in one request. `fetch_open_orders`, `fetch_closed_orders` and `fetch_orders` (open and
closed, merged by id) take `(symbol, since, limit, params)`. `fetch_my_trades` returns one trade per executed order.

Statuses: `open`, `closed` (a partial fill is `closed` with `filled` below `amount`), `canceled`, `expired`, `rejected`. `fetch_order` raises `OrderNotFound`
for an unknown id; for an order that was just created, it first searches the order lists once.

- Lists are read per wallet. `params['walletId'] = 'all'` reads every wallet, one query each; orders carry `info['wallet_id']`.
- The `symbol` filter is applied after the read. `limit` keeps the newest `limit` orders of the result. There is no cursor and no `until` argument.
- Without `since`, the closed list holds the newest 1,000 orders. The open list has no date filter.
- With `since` (milliseconds), the connector reads the whole window from `since` to now, however many orders it holds. It cuts a wide window into 3-day tiles,
  because the platform can return an incomplete list for one wide window, so a long window costs at least one request per tile.
  A `since` older than `options['maxHistoryDays']` is moved to that bound, with one warning. To walk through history, slice the result by `order['timestamp']`.
- `fetch_my_trades` is built from executed orders: price is the order's average price, amount is the filled quantity, `fee` is the order's fee,
  `info['emulated']` is `True`. There is no partial-fill detail.

`order['fee']` is `{'cost', 'currency'}` in the currency the platform booked the order in. A filled perpetual order with no fee reads `{'cost': 0.0, ...}`.

### Cancel and modify an order

`cancel_order(id, symbol)` cancels one order. After it, read the order with `fetch_order(id, symbol)` and check its status. `cancel_order` raises `OrderNotFound` for an
id the platform does not know, and for an order that is no longer open. The order may have filled a moment before: read the order and the position
(`fetch_order`, `fetch_position`) before you send another one.

The connector has no `edit_order`. To change an order, cancel it, read it again, then create the new one. The leverage is mandatory on the new order.

```python
import ccxt

resting = ex.create_order(sym, 'limit', 'buy', m['limits']['amount']['min'] * 2, round(ex.fetch_ticker(sym)['bid'] * 0.95, 2), {'leverage': 3})
try:
    ex.cancel_order(resting['id'], sym)
except ccxt.OrderNotFound:
    pass                                       # it may have filled: the read below tells
state = ex.fetch_order(resting['id'], sym)     # 'canceled', or 'closed' if it filled
if state['status'] == 'canceled':
    ex.create_order(sym, 'limit', 'buy', m['limits']['amount']['min'] * 2, round(ex.fetch_ticker(sym)['bid'] * 0.94, 2), {'leverage': 3})
```

## Advanced orders

Advanced orders are objects with their own ids and lifecycle. They place ordinary orders while they run. You read one as a single order with the id of
the object; its executions are ordinary orders whose `info` has `advanced_type` and `advanced_order_id`. Each needs a leverage, like any entry.

- **OTO** (`create_oto_order(sym, side, primaryType, primaryAmount, primaryPrice, secondarySide, secondaryType, secondaryAmount, secondaryPrice, params)`):
  both legs are `market` or `limit` (a limit leg needs its price). The second leg is placed when the first has filled. A closing second leg may not exceed
  the first.
- **TWAP** (`create_twap_order(sym, side, amount, duration, params)`): `params['frequency']` is a number of minutes (1, 3, 5, 10, 15, 20, 30) or its label such as `'MIN_5'`;
  `params['executionStrategy']` is `'uniform'` or `'randomized'`; `params['sliceType']` is `'market'` or `'limit'`. All three are required. A limit slice
  needs `params['limitPrice']`; `params['priceTolerancePercent']` is optional. `duration` is the fourth argument, **in milliseconds**: 10 minutes is
  `600000`. It is a whole number of minutes from 5 to 1,440 (300000 to 86400000), with at least two slices (`duration / frequency`). Anything else raises
  `InvalidOrder`; it is never rounded. `params['duration']` is refused.
  The connector checks the total amount: it is cut to the market's step and must reach the market's minimum, or `InvalidOrder`. It does not check the size
  of one slice. The platform can refuse a slice that would be smaller than the market's minimum, with `InvalidOrder`: use a larger amount, a longer
  `frequency` or a shorter `duration`, so that each slice is bigger.
  `cancel_twap_order(id)` stops what has not run yet, and cancels the slice orders still resting. Slices that already executed stay in your position: the cancel
  does not close or reduce it. Close what was bought with `close_position()`. A TWAP that is no longer active raises `InvalidOrder`.
- **Iceberg** (`create_iceberg_order(sym, side, amount, price, params)`): give `params['icebergAmount']` (displayed amount, not above the total) or
  `params['numberOfSlices']` (at least 2), not both. `params['placementType']` is `'fixed_price'` (default, needs `price`) or `'chase_taker'`.
  `estimate_iceberg_order(sym, amount, displayAmount=None, numberOfOrders=None)` shows the split without placing anything.
- **Scaled** (`create_scaled_order(sym, side, amount, numberOfOrders, priceRangeStart, priceRangeEnd, params)`): give `params['slicesConfig']`, a list of
  `{'index', 'price', 'rate', 'amount'}`, or `params['distribution']` (`'flat'`, `'increasing'`, `'decreasing'`) with optional `params['variance']`. Slices
  are rounded to the step, must add up to the amount, and must number `numberOfOrders`. The range start must be below its end. `estimate_scaled_order(sym,
  amount, numberOfOrders, start, end, distribution='flat', variance=None)` returns the slices.

Example: buy 0.1 ETH over 30 minutes, one slice every 5 minutes (six slices). `duration` is in milliseconds: 30 minutes is `30 * 60 * 1000 = 1800000`.
The frequency is its label in minutes, `'MIN_5'` (the number `5` is the same).

```python
eth = 'ETH/USD:USD'
t = ex.create_twap_order(eth, 'buy', 0.1, 1_800_000,
                         {'leverage': 3, 'frequency': 'MIN_5', 'executionStrategy': 'uniform', 'sliceType': 'market'})
print(t['id'], t['status'], t['info']['advancedType'])
ex.pause_twap_order(t['id'])                    # no new slice while it is paused
ex.resume_twap_order(t['id'])
ex.cancel_twap_order(t['id'])                   # stops what has not run yet
print(ex.fetch_position(eth)['contracts'])      # the slices already executed stay in the position
```

The connector refuses, before anything is sent: a duration that is not a whole number of minutes in milliseconds (`90500`), under 5 minutes or over 1,440,
or with fewer than two slices (30 minutes with `'MIN_30'` is one slice); a frequency outside the list; a missing `frequency`, `executionStrategy` or `sliceType`;
`params['duration']`. The slices that already ran are ordinary orders: cancelling the TWAP does not undo them.

Each kind (`stop`, `oco`, `oto`, `twap`, `iceberg`, `scaled`) has `fetch_<kind>_order(id)`, `fetch_<kind>_orders(symbol, since, limit, {'status': ...})` and
`cancel_<kind>_order(id)`. `fetch_child_orders(advancedOrderId, advancedType)` returns the ordinary orders an advanced order placed. The unified methods reach
them with `params['trigger'] = True` (stops) or `params['advancedType']` (`'oco'`, `'oto'`, `'twap'`, `'iceberg'`, `'scaled'`, or `'all'` in a list).
Running statuses (`active`, `triggered`, `paused`, `primary_executed` and similar) read as `open`, `completed` as `closed`, `cancelled` as `canceled`.
Cancelling an advanced order cancels the part that has not been sent yet. Read your open orders afterwards and cancel any child order that is still resting.

**Closing side.** TWAP, iceberg and scaled orders, and either leg of an OTO, are refused on the closing side of an open position of the same instrument and
wallet. Like a standalone stop, they are not cancelled when the position closes, and the platform has no reduce-only, so one could fill later on a flat
position and open or reverse one. `params['allowClosingSide'] = True` (or `options['allowClosingSide']`) accepts the risk. The quantity is then capped at
the position when the order is created, the position's leverage is used, `info['capped_to_position']` says whether the cap applied, and the order stays
yours to cancel.

**Presets.** `set_stop_preset(positionId, 'break_even' | 'stop_win', triggerPrice, targetSlPrice)` and
`set_trailing_preset(positionId, trailingPercent=..., trailingAmount=..., trailingTriggerPrice=...)` act on an open position (`stop_win` needs `targetSlPrice`).
Cancel with `cancel_stop_preset(id)` and `cancel_trailing_preset(id)`.

The `break_even` preset arms the position with a trigger. When the price reaches `triggerPrice`, the platform moves the position's stop-loss to its entry price.
`triggerPrice` is sent as you give it: the connector does not check it against the market. Setting a preset replaces any existing one, and `stop_win` works the
same way but moves the stop-loss to `targetSlPrice`.

```python
pos = ex.fetch_position(sym)
preset = ex.set_stop_preset(pos['id'], 'break_even', 160)     # at 160 the stop-loss moves to the entry price
ex.cancel_stop_preset(preset['id'])
```

Not provided: `cancel_all_orders`, `create_orders`, `cancel_orders`, `edit_order`.
`edit_order` raises `NotSupported` before anything is sent, and `has['editOrder']` is `False`: cancel the order with `cancel_order`, then create a new one (the leverage is mandatory on the new order).

## After a network failure

If the connection drops while `create_order` runs (`RequestTimeout`, `NetworkError`, an HTTP 5xx), the order may or may not exist. After a network failure the
connector never sends an order a second time. It looks the order up and returns it with `info['recovered'] = True` when it finds it. When it does not, the
error says the state is unknown: read your open orders and positions (`fetch_open_orders`, `fetch_positions`) before you send anything again.

The lookup reads the open and recent closed orders of that wallet, up to `options['recoveryTries']` times (default 3, `options['recoveryDelay']` ms apart),
looking for exactly one order with the same instrument, side and quantity, created just before the call. Advanced orders also match their own parameters.
A position stop is read back from the position.

- Found: the order is returned with `order['info']['recovered'] = True`.
- Not found, or the lookup itself failed: the original exception is raised (`RequestTimeout`, `NetworkError`, `ExchangeNotAvailable`), and its message says
  the state is unknown.

After a cut, the call can take several seconds to return, and longer in the worst case: set your own call timeout above 80 seconds. A refused session token
during a write is handled the same way: the connector signs in again, raises `AuthenticationError`, and does not replay the write.

What each exception means for a write:

| Group | Exceptions | State of the order | What to do |
|---|---|---|---|
| Refused | `InvalidOrder` and its subclasses (`OrderNotFillable`, `OrderNotFound`), `InsufficientFunds`, `PermissionDenied`, `NotSupported`, `BadRequest`, `ArgumentsRequired`, `OperationRejected` (and its subclass `MarketClosed`), `RateLimitExceeded` | Nothing was executed | Fix the order or wait, then send again |
| Unknown | `RequestTimeout`, `NetworkError`, `ExchangeNotAvailable`, `AuthenticationError` (a refused session during a write), `ExchangeError` (an error the connector does not map) | The order may exist | Read open orders and positions; never resend before |

The two groups overlap in the CCXT hierarchy, so the order of the `except` clauses matters: `RateLimitExceeded` extends `NetworkError`, `PermissionDenied`
extends `AuthenticationError`, and most refusals extend `ExchangeError`. Catch the refusals first. A wrong key also raises `AuthenticationError`, at sign-in,
before anything is sent: the read in the example does no harm then.

```python
import ccxt

# Nothing was executed: fix the order, or wait, then send again.
REFUSED = (ccxt.InvalidOrder, ccxt.InsufficientFunds, ccxt.PermissionDenied, ccxt.NotSupported, ccxt.BadRequest,
           ccxt.ArgumentsRequired, ccxt.OperationRejected, ccxt.RateLimitExceeded)
# The order may exist: read before you do anything else.
UNKNOWN = (ccxt.NetworkError, ccxt.AuthenticationError, ccxt.ExchangeError)


def read_state(ex, sym):
    """open orders and positions, or None when the read itself fails"""
    try:
        return {'orders': ex.fetch_open_orders(sym), 'positions': ex.fetch_positions([sym])}
    except (ccxt.NetworkError, ccxt.ExchangeError) as e:
        print('cannot read the state either:', type(e).__name__)
        return None


def place(ex, sym, side, amount, params):
    """-> (outcome, value): 'placed' or 'recovered' with the order, 'refused' with the error, 'unknown' with the state that was read (or None)"""
    try:
        order = ex.create_order(sym, 'market', side, amount, None, params)
    except REFUSED as e:               # first: RateLimitExceeded and PermissionDenied are subclasses of the classes in UNKNOWN
        return 'refused', e
    except UNKNOWN:                    # includes what the connector raises when it cannot find the order again
        return 'unknown', read_state(ex, sym)
    return ('recovered' if order['info'].get('recovered') else 'placed'), order
```

On `'unknown'`, look at the state before you decide: a matching open order or a changed position means the order went through. Other exceptions are in
`troubleshooting.md`.

## Minimum distance from the market

For each instrument, a limit price, a stop-loss or a take-profit must sit at least a number of ticks away from the market. The number depends on the
instrument and is not published. The connector does not check it before sending. The platform refuses a level that is too close with `InvalidOrder`, and
nothing executes. The message carries the platform's answer, which gives the minimum distance or, for a stop-loss or take-profit, the closest level allowed,
and the connector adds a plain-language hint. Move the level further away and send again. A refused change to a position's
stop leaves the previous level in place, and a market entry with a refused attached stop opens no position.

## Spot

Spot symbols look like `ETH/USDT`. Routing follows the market of the symbol; without a symbol, `params['type'] = 'spot'` selects spot.
Spot suits supervised use better than unattended bots.

- Market and limit orders, no leverage, no `reduceOnly`. `params['timeInForce']` is `GTC`, `IOC`, `FOK` or `PO` (post only). Market orders default to `FOK`.
- Every spot order carries a client order id: `params['clientOrderId']`, or a generated one, returned in `order['clientOrderId']`. A `clientOrderId` does not make a spot order unique:
  never resend a spot order without reading first. After a network failure the connector looks the order up by its exact client order id for
  about a minute, never resends, and otherwise says the state is unknown.
- `create_market_buy_order_with_cost(symbol, cost)` spends a quote amount; `params['cost']` does the same. `params['expiresAt']` is in milliseconds.
- `params['triggerPrice']` places a spot stop order, listed, read and cancelled like any spot order. `stopLossPrice` and `takeProfitPrice` on spot are
  conditional orders, which the platform has switched off (`NotSupported`). Perpetual-only parameters are refused on spot, not ignored.
- `create_order` returns the order as `open` with `filled` 0, even for a market order that fills at once. Read the real state with `fetch_order` by id. A
  just-placed order can take a few seconds to be listed, and `fetch_order` then raises `OrderNotFound`: retry every second or two.
- Spot order lists can lag behind fills by seconds to minutes, and some cancelled orders can be missing from the unfiltered list. Read the order you just
  sent by id. `fetch_order('', sym, {'clientOrderId': cid})` finds an order by client id; several matches raise `ExchangeError`.
- The fee can be charged in the base currency (buying ETH can charge ETH). `order['fees']` lists every fee row. When you sell back what you bought, subtract it.
