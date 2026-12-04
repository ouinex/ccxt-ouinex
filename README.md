# ccxt-ouinex

A CCXT connector for the Ouinex exchange (crypto perpetuals, CFDs on stocks, indices, forex, metals and commodities, and spot), sync and async.

Published and maintained by Ouinex. Source code: https://github.com/ouinex/ccxt-ouinex. We are preparing a contribution to add Ouinex to CCXT itself; until it is merged,
this package is the official way to use Ouinex with CCXT-based tools. It is not part of the CCXT project.

It is provided as is, under the MIT license, without warranty.
You are responsible for every order your code or your bot sends. Leveraged derivatives can lose more than you expect.
Nothing here is investment advice. Start on the demo platform, with minimum sizes, on money you can afford to lose.

## Install

```bash
pip install ccxt-ouinex "ccxt==4.5.89"
```

- Python 3.10 or newer. Tested on Python 3.13 and 3.14.
- CCXT `>=4.5.66,<4.6` and `websockets>=12`. Tested with CCXT 4.5.66, 4.5.84 and 4.5.89. The command above installs the tested combination, with CCXT 4.5.89.
- A bare `pip install ccxt-ouinex` installs the newest CCXT 4.5.x it finds, which may not be a version listed above. A newer 4.5.x release is accepted,
  but it is not on the tested list. The 4.6 line is refused until it has been tested, because the connector overrides CCXT internals.

## Quick start

Public data needs no key. Symbols are unified CCXT symbols: `BTC/USD:USD` (perpetual), `GER40/EUR:USD` (CFD quoted in EUR), `ETH/USDT` (spot).

```python
import ccxt_ouinex

ex = ccxt_ouinex.ouinex()
ex.load_markets()
print(ex.fetch_ticker('BTC/USD:USD'))       # best bid and ask only: no 24h statistics, no volume
print(ex.fetch_order_book('BTC/USD:USD', limit=5)['bids'][0])
```

The same, asynchronous:

```python
import asyncio
from ccxt_ouinex.async_support import ouinex
async def main():
    ex = ouinex(); print(await ex.fetch_ticker('BTC/USD:USD')); await ex.close()
asyncio.run(main())
```

Private calls need an API key. Create it in your Ouinex account settings with trading and read permissions only, never withdrawal.
A demo-platform key works on the demo platform only, and a live key on the live platform only.
Read the key from the environment and switch to the demo platform before anything else (type the values with `read -rs NAME && export NAME`: `export NAME=value` leaves the secret in the shell history):

```python
import os
import ccxt_ouinex

ex = ccxt_ouinex.ouinex({
    'apiKey': os.environ['OUINEX_API_KEY'],
    'secret': os.environ['OUINEX_API_SECRET'],
    'options': {'walletId': 'MAIN'},
})
ex.set_sandbox_mode(True)                   # demo platform; drop this line for the live platform
ex.load_markets()
print(ex.fetch_balance().get('USD'))        # free / used / total of the wallet
print(ex.fetch_positions())
```

Without `walletId`, the wallet is `MAIN`. The balance key is the margin currency of the wallet: `USD` for a wallet margined in USDT.
On the demo platform, `maker` and `taker` fees are 0 (`options.sandboxFees = 'live'` keeps the live rates).

## How it registers itself

The wheel installs two files at the root of `site-packages`, next to the `ccxt_ouinex` package.

`ccxt_ouinex_autoload.pth` contains one line:

```
import ccxt_ouinex_autoload
```

Python runs that line at every start of the environment. `ccxt_ouinex_autoload.py` imports only `os`, `sys` and `warnings`.
At start it does this and nothing else:

- It puts a small import hook at the front of `sys.meta_path`. It does not import `ccxt`, `ccxt_ouinex` or Freqtrade at start.
- It makes no network request and writes no file itself. It modifies no file of CCXT or Freqtrade.
- The hook acts on two module names only: `ccxt` and `freqtrade.exchange`. For any other import it returns nothing and steps aside.
  For those two, it wraps the loader's `exec_module` in memory so that a callback runs once the module has finished importing.
- When `ccxt` has finished importing, it calls `ccxt_ouinex.register()`. That sets `ccxt.ouinex` and `ccxt.async_support.ouinex`
  and appends `'ouinex'` to the two `exchanges` lists. It leaves `ccxt.pro` alone.
- When `freqtrade.exchange` has finished importing, it registers the Freqtrade `Ouinex` class where Freqtrade looks for exchanges.
- If a registration raises, the hook issues a `RuntimeWarning` (or writes to stderr when warnings are errors). The unrelated import goes on.

Why: `getattr(ccxt, 'ouinex')` and Freqtrade's exchange resolver then find the exchange without patching CCXT or Freqtrade.

Importing `ccxt_ouinex` directly also registers the exchange, so the hook is not needed in your own code.

To disable it, set `CCXT_OUINEX_NO_AUTOREGISTER=1` in the environment of the process. Any value other than empty, `0`, `false` or `no` disables it.
The hook checks it each time it would act, and `ccxt_ouinex` checks it when it is imported.
With it set, `ccxt.ouinex` does not exist unless you call `ccxt_ouinex.register()`.

To use the package without the hook, use the classes by their own path. Nothing needs to be registered:

```python
from ccxt_ouinex import ouinex                       # synchronous
from ccxt_ouinex.async_support import ouinex as ouinex_async
```

`pip uninstall ccxt-ouinex` removes the package, the `.pth` file and the hook module, as it removes any file it installed.
The two files are small; read them in about 100 lines.

## Before you send an order

- **Two kinds of stop.** A stop carried by a position is the position's own `stop_loss` / `take_profit` (and its trailing preset).
  The platform cancels it when the position closes. A standalone stop order has its own id and is not cancelled when a position closes.
  If it triggers while you hold no position, it opens one.
- **No reduce-only on the platform.** With `reduceOnly: True` the connector reads the position in the same wallet, caps the amount at it, then sends
  the opposite order. An oversized order leaves you flat, not reversed. The limit: the read and the order are two requests, and a resting
  `reduceOnly` limit order is not reduce-only once it is on the book. If the position closes first, the order opens a position the other way.
- **Other standalone orders.** TWAP, iceberg, scaled orders and either leg of an OTO are refused on the closing side of an open position,
  for the same reason. `params['allowClosingSide'] = True` accepts the risk; the quantity is then capped at the position.
- **Leverage.** Leverage is mandatory on every perpetual order, and it must be a whole number inside `market['limits']['leverage']`. Give it as
  `params['leverage']`, or with `set_leverage(n, symbol)`, or as `options['defaultLeverage']`, in that order of precedence. With none, `create_order` raises
  `ArgumentsRequired`; a value outside the range or not whole raises `InvalidOrder`. Nothing is sent in either case. `set_leverage` stores the value in the
  connector and sends it with each order; the platform has no leverage setting of its own. Margin is cross, per wallet.
- **One sub-wallet per strategy.** The platform keeps one position per instrument and wallet and nets everything the wallet does into it.
  Two strategies in one wallet share positions, stops, leverage and margin. The connector does not create sub-wallets: create them in the Ouinex application, or through the platform's own API.
  Select one with `options['walletId']` or `params['walletId']`, by id or by name. A name needs a key that may read wallets; an id always works.
  `'all'` is for reads only. Write to each wallet from one process only, with one key per wallet.
- **Spot suits supervised use better than unattended bots.** A `clientOrderId` does not make a spot order unique: never resend a spot order without reading first. Its spot order lists can lag behind
  a fill. Read a spot order by its id with `fetch_order`, not from a list.
- **Minimum distance from the market.** For each instrument, a limit price, stop-loss or take-profit must sit at least a number of ticks away from
  the market. The number is not published. The connector does not check it
  before sending. A level that is too close is refused with `InvalidOrder`, and nothing is executed. Move the level further away.
- **After a network failure.** After a network failure the connector never sends an order a second time. It looks the order up and returns it with
  `info['recovered'] = True` when it finds it. When it does not, the error says the state is unknown: read your open orders and positions
  (`fetch_open_orders`, `fetch_positions`) before you send anything again.

Which stop to use:

| You want to | Use |
|---|---|
| Protect an open position with a stop-loss or take-profit | `stopLossPrice` / `takeProfitPrice` on the position's closing side |
| Protect it with both (OCO) | Both together, or `create_oco_order()` |
| Trail an open position | `trailingPercent` / `trailingAmount` on its closing side |
| Open a position with a stop already attached | `params['stopLoss']` / `params['takeProfit']`, sent with the entry |
| Open or add to a position when a price is reached | A standalone stop order (`triggerPrice`) |
| Reduce or close a position | `close_position()`, a `reduceOnly` market order, or the position's own stop |

The closing side is the side that reduces the position: sell for a long, buy for a short.
A position stop covers the whole position and closes at market. It comes back as an order with an id such as `<position id>:sl`.

```python
ex.set_sandbox_mode(True)                   # demo platform
sym = 'SOL/USD:USD'
ex.create_order(sym, 'market', 'buy', 1, None, {'leverage': 3, 'stopLoss': {'triggerPrice': 100}})   # entry with an attached stop
pos = ex.fetch_positions([sym])[0]
ex.create_order(sym, 'market', 'sell', pos['contracts'], None, {'stopLossPrice': 110})   # stop on the open position: its whole size
ex.close_position(sym)
```

## What is supported

| Area | Methods |
|---|---|
| Markets | `load_markets`, `fetch_markets`, `fetch_currencies`, `fetch_time`, `fetch_status` |
| Prices | `fetch_ticker`, `fetch_tickers` (bid and ask), `fetch_ohlcv` (`1m` to `1M`), `fetch_order_book` (one-shot WebSocket snapshot) |
| Account | `fetch_balance`, `fetch_wallets`, `fetch_positions`, `fetch_position`, `fetch_funding_history` |
| Orders | `create_order` (market and limit), `cancel_order`, `fetch_order`, `fetch_orders`, `fetch_open_orders`, `fetch_closed_orders` |
| Trades | `fetch_my_trades` (emulated from orders) |
| Positions | `close_position`, `reduceOnly` (emulated), `set_leverage` / `fetch_leverage` / `set_margin_mode` (emulated, cross only) |
| Stops | `create_stop_order`, `create_stop_limit_order`, `create_stop_loss_order`, `create_take_profit_order`, trailing helpers, `create_oco_order` |
| Advanced | `create_oto_order`, `create_twap_order`, `create_iceberg_order`, `create_scaled_order`, stop and trailing presets, `fetch_<kind>_order(s)` |
| Spot | market and limit orders with a client order id, `create_market_buy_order_with_cost`, stop orders |

Not supported: WebSocket streams and a `ccxt.pro` class, `edit_order`, `cancel_all_orders`, `create_orders`, `cancel_orders`,
`fetch_trades`, funding-rate methods, isolated margin, transfers, deposits and withdrawals.
A perpetual order has no client order id. Candle volume is `None` by default.

## Freqtrade

```bash
pip install "ccxt-ouinex[freqtrade]"
```

The extra installs `freqtrade==2026.9` and `ccxt==4.5.89`, the combination the adapter is built and tested with. Freqtrade 2026.9 declares Python 3.11 or newer;
the adapter was tested on Python 3.13. The adapter also ran its offline tests in the official Freqtrade 2026.9 Docker image, which carries CCXT 4.5.84.
Do not upgrade Freqtrade or CCXT on their own: the adapter overrides Freqtrade internals, and the pins mark what has been tested.

- The exchange name in your configuration is `ouinex`. Trading mode is `futures`, margin mode is `cross`. Spot is not available through the adapter.
- The plain `freqtrade` command finds the exchange through the hook described above.
  `freqtrade-ouinex` is the same command run after registering the exchange explicitly. Use it when the hook is disabled or not installed.
- `stoploss_on_exchange`: your strategy chooses with its own `order_types["stoploss_on_exchange"]`; Freqtrade's default is `false`, and the example below sets it to `true`.
  The stop is the position's own stop-loss. It covers the whole position, so with it on the bot refuses to open a trade on a pair its wallet already holds. Use one wallet per bot.
- Use market orders. A resting limit exit is not reduce-only on the platform.
- Give the wallet in `ccxt_config`. Put the key in the environment, not the file: `FREQTRADE__EXCHANGE__KEY` and `FREQTRADE__EXCHANGE__SECRET`.

This is the part of a dry-run configuration that is specific to Ouinex. The complete file, field by field, is in the `freqtrade` guide (`python -m ccxt_ouinex docs freqtrade`). It needs no key. Create the user directory once with `freqtrade create-userdir --userdir user_data`.

```json
{
    "dry_run": true,
    "trading_mode": "futures",
    "margin_mode": "cross",
    "stake_currency": "USD",
    "order_types": {"entry": "market", "exit": "market", "stoploss": "market", "stoploss_on_exchange": true},
    "entry_pricing": {"price_side": "other"},
    "exit_pricing": {"price_side": "other"},
    "exchange": {
        "name": "ouinex",
        "key": "",
        "secret": "",
        "ccxt_config": {"options": {"walletId": "MAIN"}},
        "pair_whitelist": ["BTC/USD:USD", "ETH/USD:USD"]
    }
}
```

Freqtrade does not combine `dry_run` with `demo_trading`:

- **Demo:** set `"dry_run": false`, add `"demo_trading": true` under `exchange`, and use a demo key. Orders go to the demo platform.
- **Live:** set `"dry_run": false`, leave `demo_trading` out, and use a live key, only after a dry run and a demo run.

A top-level `sandbox` field is not read by Freqtrade. Leverage must be whole: the adapter sends the integer part of the strategy's leverage.

## Check your setup

```bash
python -m ccxt_ouinex doctor                       # live platform: public checks, and reads only with a key
python -m ccxt_ouinex doctor --write-probes        # live platform: also send the write probes (see below)
python -m ccxt_ouinex doctor --demo                # demo platform
python -m ccxt_ouinex doctor --wallet my-bot       # a sub-wallet, by name or id (default MAIN)
python -m ccxt_ouinex doctor --report report.txt   # also write the results as plain text
```

`ccxt-ouinex doctor --demo` is the same command: the package installs a `ccxt-ouinex` command that runs `python -m ccxt_ouinex`.
There are two subcommands, `doctor` and `docs` (see "Documentation"). `doctor` prints one `OK`, `WARN` or `FAIL` line per check, and a line saying what to do for each `WARN` and `FAIL`:

- your install: Python, CCXT against the supported range, the connector, Freqtrade if present, and that `ccxt.ouinex` and `ccxt.async_support.ouinex` exist;
- the platform: loads the public markets and reports the count and the time taken;
- the WebSocket: one public order-book read, with a 10 s limit (`fetch_order_book` needs outbound `wss`);
- your clock: a warning above 5 seconds of difference from the platform;
- your key, only when both `OUINEX_API_KEY` and `OUINEX_API_SECRET` are set in the environment: it signs in, probes each operation the connector needs,
  and names every missing permission. The write probes are real write requests that target an instrument or an id that does not exist: nothing is created, cancelled or changed,
  and the doctor reads from the answer whether the permission is missing. They run on the demo platform; on the live platform only with `--write-probes`, and without it the
  doctor says the write permissions were not checked. An answer it does not recognise is reported as `could not be checked`, never as present;
- your wallet: the balance and the number of open positions of `--wallet`. Read only.

Without a key it runs the public checks and stops with exit code 0. The exit code is 1 when any check fails. The report file contains no key, secret or token.
It does contain your wallet balance and position count, so read it before you share it.

## Documentation

Seven pages ship inside the package: the entry page `index` and six guides (account and keys, orders, market data, Freqtrade, troubleshooting, options).
`docs` lists the six guides; `docs index` prints the entry page.

```bash
python -m ccxt_ouinex docs                         # list the six guides
python -m ccxt_ouinex docs orders                  # print one (`docs index`: the entry page)
python -m ccxt_ouinex docs --path                  # the folder that holds them
```

Read them online at https://github.com/ouinex/ccxt-ouinex/tree/main/ccxt_ouinex/docs. AI assistants: start with `python -m ccxt_ouinex docs index`.

## Errors you may see

| Exception | Meaning here |
|---|---|
| `ArgumentsRequired` | No leverage given: the leverage is mandatory on every order |
| `InvalidOrder` | Amount below the minimum or off the step, leverage out of range, level too close to the market, stop on the wrong side, order refused by a connector guard |
| `InsufficientFunds` | Not enough free margin in that wallet. Check `walletId` as well as the balance |
| `AuthenticationError` | Key or secret wrong, disabled or expired, or a demo key on the live platform (or the opposite) |
| `PermissionDenied` | The key lacks a permission; the message names it |
| `RateLimitExceeded` | Throttled by the platform. The connector paces itself at 4 requests a second by default |
| `OrderNotFound` (subclass of `InvalidOrder`) | Unknown id, or a position that is no longer open. Spot orders can take seconds to be listed |
| `OrderNotFillable` (subclass of `InvalidOrder`) | A market order found no liquidity or no quote |
| `MarketClosed` | Trading is disabled on the instrument (CFDs have sessions) |
| `BadRequest` | A wallet name that does not resolve, is ambiguous, or that the key cannot read |
| `NetworkError`, `RequestTimeout` | The state of an order may be unknown: read your open orders and positions before you send anything again |

`TokenRefused` is defined by the connector (`from ccxt_ouinex.base import TokenRefused`) and extends `AuthenticationError`. Every other class comes from CCXT.
The full table is in `python -m ccxt_ouinex docs troubleshooting`; the example that separates refusals from unknown states is in `python -m ccxt_ouinex docs orders`.

## Support, versions, license

Questions and problem reports: desk@ouinex.com. Website: https://ouinex.com.

MIT license. The package follows specific CCXT versions (see "Install"), because it overrides CCXT internals: use the versions listed there.

## Changelog

- **0.9.4**: first release on PyPI.
