# Market data

Public market data needs no API key. This guide covers symbols, finding an instrument, the fields of a market, tickers, the order book,
candles, the platform clock, request pacing, and async use. Orders are in `orders.md`, accounts in `account.md`.

```python
import ccxt_ouinex

ex = ccxt_ouinex.ouinex()
ex.load_markets()
```

## Symbols and platform ids

Use unified CCXT symbols everywhere:

| Market | Symbol | Examples |
|---|---|---|
| Perpetual quoted in USD | `BASE/USD:USD` | `BTC/USD:USD`, `ETH/USD:USD`, `XAU/USD:USD`, `AAPL/USD:USD` |
| Perpetual quoted in another currency | `BASE/QUOTE:USD` | `GER40/EUR:USD`, `USD/JPY:USD`, `JP225/JPY:USD` |
| Spot | `BASE/QUOTE` | `BTC/USD`, `ETH/USDT`, `ETH/EUR` |

Every perpetual settles in `USD`: the connector sets that for all of them. The platform holds the margin and P&L in USDT, and the connector counts
1 USDT as 1 USD. The real currency stays visible in `market['settleId']` (`USDT`) and `market['info']['margin_currency_id']`.
Products quoted in another currency are not linear (`linear` and `inverse` are both `False`). See `account.md` for what that means for P&L and fees.

The platform's own id is `market['id']`: `BTCUSD`, `XAUUSD`, `GER40`, `ETHUSDT`. A spot market and a perpetual can share an id: `BTCUSD` is both
`BTC/USD` and `BTC/USD:USD`. Always pass unified symbols; ids are for reading the platform's raw data in `market['info']`.
The connector leaves out ids that are not tradable markets.

## Find an instrument

`ex.markets` maps every symbol to its market. Filter it by base asset, type or product class:

```python
gold = [s for s, m in ex.markets.items() if m['swap'] and m['base'] == 'XAU']
indices = [s for s, m in ex.markets.items() if m['swap'] and m['info']['class'] == 'indexes']
stocks = [s for s, m in ex.markets.items() if m['swap'] and m['info']['class'] == 'stocks']
spot = [s for s, m in ex.markets.items() if m['spot'] and m['quote'] == 'USDT']
print(gold, indices[:3], stocks[:3], spot[:3])
print(ex.market('GER40/EUR:USD')['id'])
```

Perpetuals have a product class in `market['info']['class']`: `perpetual` (crypto), `stocks`, `indexes`, `forex`, `metals` and `commodities`.
Only the `perpetual` class is crypto. The other classes are contracts on stocks, indices, forex pairs, metals and commodities, listed as swaps too.
The set of markets changes over time: read `ex.markets` instead of keeping a list. The markets that `ex.load_markets()` returns are the ones
the platform lists at that moment, and `market['active']` is `False` for an inactive market or one that only allows closing.

## Fields of a market

```python
m = ex.market('XAU/USD:USD')
print(m['precision'], m['limits'], m['contractSize'], m['active'], m['info']['market_status'])
```

| Field | Meaning |
|---|---|
| `precision['amount']` | Amount step. An amount must be a multiple of it (`ex.amount_to_precision(symbol, amount)` rounds it). |
| `precision['price']` | Price tick (`ex.price_to_precision(symbol, price)`). |
| `limits['amount']['min']`, `['max']` | Smallest and largest order size, in base units. |
| `limits['leverage']['min']`, `['max']` | Leverage range of a perpetual. Leverage must be a whole number inside it. |
| `limits['cost']['min']`, `['max']` | Spot only: the quote amount range of an order. |
| `contractSize` | `1.0` on perpetuals: one unit of `amount` is one unit of the base asset. Gold trades in whole ounces. |
| `maker`, `taker` | Base fee rate of the product class. See `account.md`. |
| `active` | `False` when the instrument is inactive or close-only. |
| `info` | The platform's raw row: `class`, `market_status`, `close_only`, `step_size`, `lot_size`, `price_decimals`, `quantity_decimals`, `funding_data`. |

Hours: CFD markets (stocks, indices, forex, metals, commodities) have trading sessions, and crypto perpetuals do not. `market['info']['market_status']`
holds the market's current status, for example `open`. The connector has no session calendar. Orders sent to a closed market raise `MarketClosed`,
and a market order with no quote raises `OrderNotFillable`. Candles of a closed market are missing, so a candle call can return fewer bars than you asked for.

## Tickers

```python
t = ex.fetch_ticker('BTC/USD:USD')
print(t['bid'], t['ask'], t['datetime'], t['last'])
tickers = ex.fetch_tickers(['BTC/USD:USD', 'ETH/USD:USD'])
```

The platform publishes best bid and ask only. A ticker has `bid`, `ask`, `timestamp` and `datetime` (the time of the quote). Everything else is `None`:
`last`, `close`, `high`, `low`, `vwap`, `baseVolume`, `quoteVolume`, `open`, `change`. Spot tickers also carry `percentage` when the platform sends the
24-hour change. A strategy that needs volume or a 24-hour range cannot get it from this connector.

`last` stays `None` unless you set `options['tickerLast'] = 'mid'`. Then `last` and `close` equal `(bid + ask) / 2` when both exist. Any other value
raises `BadRequest`.

```python
ex.options['tickerLast'] = 'mid'
```

`fetch_tickers()` without symbols returns every market of `options['defaultType']`, which is `swap`. Pass spot symbols, or set `defaultType` to `spot`, for
spot tickers. The ticker is a separate feed from the order book, so the two can differ slightly at one instant. A market order executes against the book:
when the difference matters, read the price from the book.

## Order book

```python
book = ex.fetch_order_book('BTC/USD:USD', limit=5)
print(book['bids'][0], book['asks'][0], book['datetime'])
```

The platform has no order-book query. `fetch_order_book` opens a WebSocket (`wss`) to the platform host, reads one snapshot, and closes it.
That has network consequences:

- Outbound `wss` (port 443) to the platform host must be open. A proxy or firewall that blocks WebSocket makes the call fail with `NetworkError` or
  `RequestTimeout`. `python -m ccxt_ouinex doctor` tests this path.
- It needs the `websockets` package (version 12 or newer, installed with the connector). Without it, the call raises `NotSupported`.
- The wait limit is `options['wsTimeout']`, in milliseconds (default 10000).
- Each call counts against the request pacing, and each call opens a new connection. Do not poll it in a tight loop.
- `limit` keeps the best `limit` levels per side. Bids are sorted descending and asks ascending. Each level is `[price, amount]`.

There are no WebSocket streams, and no `ccxt.pro` class.

## Candles

```python
bars = ex.fetch_ohlcv('XAU/USD:USD', '1h', limit=5)
for ts, o, h, l, c, v in bars:
    print(ex.iso8601(ts), o, h, l, c, v)        # v is None
```

- **Timeframes:** `1m 5m 10m 15m 30m 1h 4h 8h 1d 1w 1M`. Other values raise `BadRequest`. There is no `2h` or `12h`.
- **Stamps:** each bar is stamped with its open time, in UTC milliseconds, in ascending order. The bar being built is included: when the call reaches the present, the last bar is still forming.
- **`limit`:** the number of bars. The default is `options['fetchOHLCVDefaultLimit']`, 100. Larger values are capped at `options['fetchOHLCVMaxLimit']`
  per call, 10000 by default.
- **`since`:** with `since`, you get the first `limit` bars from `since`. Without it, you get the last `limit` bars up to now.
- **Fewer bars than asked:** `limit` bars come back when they exist. A market that was closed has no bars for those hours, and the history can have gaps.
  Some instruments have candles from before the platform launched: they are reference prices, not trading on the platform.
- **Large calls:** a call for tens of thousands of bars takes several seconds. If you raise `fetchOHLCVMaxLimit`, raise `ex.timeout` too
  (milliseconds, default 10000).
- **Volume:** `None`: volume is not provided by default. `options['ohlcvVolume']` changes that for tools that cast volume with `float()`:
  `'nan'` gives `float('nan')`, and `0` (or `'0'`, `'zero'`) gives `0.0`. `'volume_from'` and `'volume_to'` expose the platform's raw fields.
  Any other value raises `BadRequest` at the first call. A strategy that filters on `volume > 0` never trades.
- **Monthly bars:** the date range of `1M` counts 31 days per month.

To page forward through history, restart from the last bar plus one timeframe:

```python
frame = ex.parse_timeframe('1h') * 1000
since = ex.milliseconds() - 5 * 24 * 3600 * 1000
history = []
while since < ex.milliseconds():
    chunk = ex.fetch_ohlcv('BTC/USD:USD', '1h', since, 1000)
    if not chunk:
        break
    history += chunk
    since = chunk[-1][0] + frame
print(len(history))
```

### Candles to a pandas DataFrame

`ccxt-ouinex` does not install pandas. Install it yourself (`pip install pandas`) if you want a DataFrame. The volume column is `None` unless you set
`options['ohlcvVolume']`, so the example drops it. When the call reaches the present, the last bar is still being built: drop it when you need closed bars only.

```python
import pandas as pd

bars = ex.fetch_ohlcv('BTC/USD:USD', '1h', limit=100)
frame = pd.DataFrame(bars, columns=['timestamp', 'open', 'high', 'low', 'close', 'volume']).drop(columns='volume')
frame.index = pd.to_datetime(frame.pop('timestamp'), unit='ms', utc=True)
closed = frame.iloc[:-1]
print(closed.tail(3))
```

## Platform time

`ex.fetch_time()` returns the platform time in milliseconds, read from the HTTP `Date` header of a light public request. Its resolution is one second,
because the header is truncated. It costs one request. The value is kept on the instance, so do not call it from two threads at once.
`ex.fetch_status()` returns `{'status': 'ok' | 'maintenance' | 'error', ...}` and never raises: `maintenance` means an HTTP 5xx.
The connector signs in with the key and secret and signs no request with a timestamp, so it needs no clock adjustment. A clock far off still matters for
time windows and sessions: `doctor` warns above 5 seconds of difference.

## Request pacing and rate limits

The connector paces itself: `rateLimit` is 250 ms, which is 4 requests a second at most. This is the connector's own setting; the platform's limits are in its API reference (`https://api.ouinex.com`).
Every request goes through the CCXT throttler, the order-book snapshot included. Change it in the constructor:

```python
slow = ccxt_ouinex.ouinex({'rateLimit': 1000})        # one request a second
```

Do not set it much below 250. The platform protects itself against bursts: it rejects requests with `RateLimitExceeded` (a throttle error or HTTP 429),
and a burst can also make the connection reset. Keep `enableRateLimit` on.

When the platform throttles a request, the connector raises `RateLimitExceeded` with a message that starts with the fix. It does not retry
(`options['maxRetriesOnFailure']` is 0, and must stay 0), and it never replays a write. Wait a little and send the read again. A rejected write was not
executed. Ask for fewer symbols, and avoid wide history windows: one request per page of 100 rows, and one per 3-day tile. A single `fetch_order` costs one
request on a perpetual. List calls cost one request per page of 100 rows.

## Async

The async class has the same methods and the same options:

```python
import asyncio
from ccxt_ouinex.async_support import ouinex

async def main():
    ex = ouinex()
    try:
        print(await ex.fetch_ticker('BTC/USD:USD'))
        bars = await ex.fetch_ohlcv('BTC/USD:USD', '1h', limit=3)
        print(len(bars))
    finally:
        await ex.close()            # always close, or aiohttp reports an unclosed session

asyncio.run(main())
```

Await every call and call `await ex.close()` when you are done. The public calls use `aiohttp`. The private calls are written once, in the synchronous class:
the async class runs them in a thread on a synchronous twin built from the same keys, options, hosts and markets.
At every call the twin receives the current state of the async object (options, hosts, keys, `timeout`, `rateLimit`, proxy and TLS settings), so a change you make
to an option applies to the next call; see `options.md`. The write lock still applies, so two async orders on one wallet with the same key leave one at a time.
Importing `ccxt_ouinex` also registers `ccxt.ouinex` and `ccxt.async_support.ouinex`, so `getattr(ccxt, 'ouinex')` works.
