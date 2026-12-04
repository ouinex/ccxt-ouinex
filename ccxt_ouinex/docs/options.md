# Options reference

Every option of the connector, with its type, its default and its effect. Options live in `exchange.options`. Set them in the constructor or on the instance:

```python
import ccxt_ouinex

ex = ccxt_ouinex.ouinex({'options': {'walletId': 'MAIN', 'tickerLast': 'mid'}})
ex.options['defaultLeverage'] = 3
print(ex.options['fetchOHLCVMaxLimit'])
```

In Freqtrade, put options under `exchange.ccxt_config.options` (see `freqtrade.md`). The async class takes the same options and runs its private calls on a
synchronous twin: at every call the twin receives the current state of the async instance (options, hosts, keys, `timeout`, `rateLimit`, proxy and TLS
settings), so a change made after the first call, such as `set_sandbox_mode(True)` or a new `defaultLeverage`, applies to the next order. A session token
belongs to the hosts and the key it was obtained for: after a switch between the live and the demo platform, or a change of key, it is dropped and the
connector signs in again, and it forgets the wallet names, margin currencies and limit prices it had remembered. The same holds for the synchronous class.
The proxy and TLS verification settings of the object apply to private calls as well as public ones.

Defaults below are what a new instance holds. A few options are absent from a new instance and take the default shown when the connector
reads them; they appear in `ex.options` once you set them or once the connector sets them.

Arguments in `params` win over options: `params['walletId']` over `options['walletId']`, `params['allowClosingSide']` over `options['allowClosingSide']`,
and `params['leverage']` over `set_leverage()` and `defaultLeverage`.

## Wallet and leverage

Which wallet a call uses, and how leverage is chosen.

| Option | Type | Default | Effect |
|---|---|---|---|
| `walletId` | str or None | `None` | Wallet that carries orders and reads: `MAIN`, a wallet id, or a wallet name. `None` means `MAIN`. Overridden by `params`. See `account.md`. |
| `accountId` | str or None | `None` | Same as `walletId`, and takes precedence over it. The name the platform's unified parameters use. |
| `defaultLeverage` | int or None | `None` | Leverage used by a perpetual order when neither `params['leverage']` nor `set_leverage()` gave one. Without any, `create_order` raises `ArgumentsRequired`. |
| `leverageBySymbol` | dict | `{}` | Filled by `set_leverage()`: unified symbol to leverage. `create_order` uses it when `params['leverage']` is absent. |
| `allowClosingSide` | bool | `False` | `True` lets TWAP, iceberg, scaled and OTO orders through on the closing side of an open position. `params['allowClosingSide']` overrides it. |
| `legacyAttachedStopLossPrice` | bool | `False` | `True` restores an earlier meaning of scalar `stopLossPrice` / `takeProfitPrice` (attached to an entry), with one warning per process. Leave it `False`. |

`walletId` and `accountId` follow the precedence in `account.md`. Leverage follows the order in `orders.md`: `params['leverage']`, then `set_leverage()`,
then `defaultLeverage`.

## Market data

Tickers, candles, the order book and FX rates.

| Option | Type | Default | Effect |
|---|---|---|---|
| `defaultType` | str | `'swap'` | Market type for calls without a symbol: `swap` or `spot`. Also selects the markets `fetch_tickers()` returns without symbols. |
| `tickerLast` | str or None | `None` | `None` leaves `last` empty in tickers. `'mid'` sets `last` and `close` to (bid + ask) / 2. Any other value raises `BadRequest`. |
| `ohlcvVolume` | None, str or number | `None` | `None` gives a `None` candle volume. `'nan'` gives NaN, `0` (also `'0'`, `'zero'`) gives 0.0, `'volume_from'` / `'volume_to'` expose the raw field. |
| `fetchOHLCVMaxLimit` | int | `10000` | Largest number of bars per `fetch_ohlcv` call. Raise `ex.timeout` too if you raise it a lot. |
| `fetchOHLCVDefaultLimit` | int | `100` | Number of bars when `limit` is not given. |
| `wsTimeout` | int (ms) | `10000` | Time `fetch_order_book` waits for its WebSocket snapshot. |
| `settleRateTtl` | int (s) | `60` | How long `fetch_quote_to_settle_rate` keeps a rate per currency pair. `0` turns the cache off. |
| `settleRateMaxAgeHours` | int | `72` | When the FX market has no bid and ask, the rate comes from its latest hourly candle if that candle is not older than this many hours. |

See `market-data.md` for what each one changes in the data you receive.

## Fees and the demo platform

The fee rates the markets carry.

| Option | Type | Default | Effect |
|---|---|---|---|
| `sandboxFees` | str | `'zero'` | `'zero'` sets `maker` and `taker` to 0 on the demo platform; `'live'` keeps the live base rates there. Live mode is never affected. |
| `takerFee` | number or None | `None` | Overrides `taker` on every market. `None` keeps the base rate of each product class. |
| `makerFee` | number or None | `None` | Overrides `maker` on every market. `None` keeps the base rate of each product class. |

`takerFee` and `makerFee` apply to every market at once. Do not set one global rate when you trade products with different rates.

## After a network failure

How the connector looks for an order whose creation was cut off. It never sends the order again.

| Option | Type | Default | Effect |
|---|---|---|---|
| `recoveryTries` | int | `3` | Reads of the order lists after a network cut during a perpetual `create_order`, to find the order. `1` is a single read. |
| `recoveryDelay` | int (ms) | `4000` | Pause between two of those reads. None before the first. |
| `recoveryWindow` | int (ms) | `5000` | An order created within this time before the call counts as a candidate when the connector looks for an order after a cut. |
| `spotRecoveryTries` | int | `12` | Lookups by client order id after a network cut during a spot `create_order`. |
| `spotRecoveryDelay` | int (ms) | `5000` | Pause between two spot lookups. The default makes about a minute in all. |
| `spotMarketTimeInForce` | str | `'fok'` | Time in force of a spot market order when `params['timeInForce']` is absent. |

A perpetual search takes `recoveryTries` reads, `recoveryDelay` apart. A spot search takes `spotRecoveryTries x spotRecoveryDelay`, about a minute with the
defaults. Set your own call timeout above that total.

## Listing and history reads

How much the connector reads, and how it cuts long windows.

| Option | Type | Default | Effect |
|---|---|---|---|
| `maxOrderPages` | int | `10` | Pages of 100 rows read when listing or searching orders without `since`. The default limits the closed list to the newest 1,000 orders. |
| `maxWindowOrderPages` | int | `100` | Safety cap on pages read inside one tile of a `since` window of closed orders. |
| `maxPositionPages` | int | `10` | Pages of 100 rows read when listing positions, closed positions and funding rows. |
| `historyTileDays` | int | `3` | Width in days of the windows a history read with `since` is cut into. A window no wider than this is one request window. |
| `maxHistoryDays` | int | `400` | A `since` older than now minus this many days is moved to that bound, with one warning per process and method. |
| `historyCacheMinutes` | int | `60` | Funding rows of a tile that ended more than this many minutes ago are kept in the process and not asked again. Orders and positions are never cached. |
| `limitPricesMax` | int | `1000` | Most limit prices the connector remembers for resting orders (the platform lists them without a price). Remembered for the life of the process. |
| `marginCurrencyRetryMs` | int (ms) | `300000` | How long a wallet with no position and no order stays "margin currency unknown" before `fetch_balance` looks again. |

A `since` window is read in tiles of `historyTileDays` days, because the platform can return an incomplete list for one wide window. Do not raise
`historyTileDays` to save requests.

## Switches the connector sets by itself

These change after the first refusal. You can set them first if you already know the answer.

| Option | Type | Default | Effect |
|---|---|---|---|
| `marginOrderLookup` | bool | `True` | `fetch_order` on a perpetual reads one order directly. Set to `False` by itself if the key lacks that permission, so the refused request is not sent again. |
| `spotOrderIdFilter` | bool | `True` | Spot `fetch_order` filters by order id. Set to `False` by itself if the platform refuses the filter. |
| `estimateAsMutation` | bool | `False` | Set to `True` by itself the first time the platform refuses `estimate_iceberg_order` / `estimate_scaled_order` as a query. |
| `maxRetriesOnFailure` | int | `0` | CCXT transport retries. Keep it 0: a write must never be replayed. |

Leave `maxRetriesOnFailure` at 0. Raising it would let CCXT replay a write after a failure.

## Recipes

Tools that cast the candle volume with `float()` fail on a `None` volume:

```python
ex = ccxt_ouinex.ouinex({'options': {'ohlcvVolume': 'nan'}})        # or 0
```

Tools that read `last` from a ticker:

```python
ex = ccxt_ouinex.ouinex({'options': {'tickerLast': 'mid'}})
```

A bot that always trades with the same leverage:

```python
ex = ccxt_ouinex.ouinex({'options': {'defaultLeverage': 2}})
```

A slower pace, for a key shared by several bots (this one is a setting of the exchange object, not an option):

```python
ex = ccxt_ouinex.ouinex({'rateLimit': 1000})
```

Live fee rates on the demo platform, to see what a strategy would pay:

```python
ex = ccxt_ouinex.ouinex({'options': {'sandboxFees': 'live'}})
ex.set_sandbox_mode(True)
```

## Settings outside `options`

These are CCXT settings of the exchange object, not entries of `options`:

| Setting | Default | Effect |
|---|---|---|
| `rateLimit` | `250` ms | Minimum time between requests: 4 a second at most. Do not set it much lower. |
| `enableRateLimit` | `True` | Keeps the throttler on. Keep it on. |
| `timeout` | `10000` ms | Request timeout. Raise it for very large candle calls. |
| `apiKey`, `secret` | none | Your key. Read them from the environment. |

Methods that change settings: `ex.set_sandbox_mode(True)` and `ex.enable_demo_trading(True)` switch to the demo hosts. `ex.set_leverage(n, symbol)` fills
`leverageBySymbol`.

## Environment variables

| Variable | Read by | Effect |
|---|---|---|
| `OUINEX_API_KEY`, `OUINEX_API_SECRET` | `python -m ccxt_ouinex doctor` | The key the doctor checks. Your own code reads them only if you pass them to the constructor. |
| `FREQTRADE__EXCHANGE__KEY`, `FREQTRADE__EXCHANGE__SECRET` | Freqtrade | The key Freqtrade uses. Keep keys out of config files. |
| `CCXT_OUINEX_NO_AUTOREGISTER` | The start-up hook and `ccxt_ouinex` | Any value other than empty, `0`, `false` or `no` stops the automatic registration of `ccxt.ouinex` and the Freqtrade class. |
