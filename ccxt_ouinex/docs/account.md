# Account: keys, platforms, wallets, balances and positions

This guide covers what you set up in your Ouinex account and what the connector reads from it: API keys and their permissions,
the demo and live platforms, wallets, balances, positions, products quoted in another currency, funding, fees, and margin.
Orders are in `orders.md`, market data in `market-data.md`, exceptions in `troubleshooting.md`.

## Create an API key

Create the key in the API key settings of your Ouinex account. Choose its permissions one by one. A bot key needs to read and to trade
derivatives, and nothing else. The derivatives family appears on the key screen only if derivatives are enabled on your account.

Rules for every key:

- Never tick a withdrawal, transfer or conversion permission (for example `create_withdrawal_crypto`, `create_withdrawal_fiat`,
  `create_wallet_transfer`, `create_conversion_order`). Key-management permissions cannot be given to an API key. If a key leaks, the worst case should be a bad trade, not a withdrawal.
- Set an expiry date and pick a short one.
- A trader key requires an IP allow-list of 1 to 3 addresses. Enter the public address of each machine that runs the bot.
- Use one key per bot (one key per wallet), so you can revoke one without stopping the others. The write lock is kept per key and wallet (see "What the write lock guarantees").
- Leave the HMAC option off when you create the key (`hmac_required`). The connector does not sign requests with an HMAC: a key created with that option on cannot place spot orders through it.
- Rotate keys on a schedule: create the new key, put it in the environment, restart, then delete the old one.
- Never write a key in a file you version or share. Read it from the environment:

```bash
read -rs OUINEX_API_KEY && export OUINEX_API_KEY
read -rs OUINEX_API_SECRET && export OUINEX_API_SECRET
```

`read -rs` takes the value without echoing it and without writing it to the shell history; an `export NAME=value` line leaves the secret in the history.

```python
import os
import ccxt_ouinex

ex = ccxt_ouinex.ouinex({'apiKey': os.environ['OUINEX_API_KEY'], 'secret': os.environ['OUINEX_API_SECRET']})
```

### Permissions

The permission names are exact lowercase strings. Search the key screen for each name.

| Permission | What it unlocks | Need |
|---|---|---|
| `accounts_balances` | `fetch_balance`, `fetch_wallets` (balances) | Required |
| `open_derivatives_positions` | `fetch_positions`, `reduceOnly`, `close_position` | Required |
| `open_derivatives_orders` | `fetch_open_orders`, `fetch_order`, recovery after a network cut | Required |
| `closed_derivatives_orders` | `fetch_closed_orders`, `fetch_order` for filled orders, `fetch_my_trades` | Required |
| `create_derivatives_order` | Every entry and exit, `close_position()`, and the advanced derivatives orders | Required |
| `cancel_derivatives_order` | `cancel_order` and the advanced cancels | Required |
| `update_open_derivatives_position` | The stop of an open position: `stopLossPrice`, `takeProfitPrice`, trailing, `cancel_order` on a stop id | Needed for any position stop |
| `wallets` | Addressing a wallet by name, and the names in `fetch_wallets()` | Recommended |
| `derivatives_funding_history` | `fetch_funding_history` | Recommended |
| `closed_derivatives_positions` | The instrument of funding rows of positions that have closed, and the closing fill of a stop | Recommended |
| `estimate_derivatives_order` | `estimate_iceberg_order`, `estimate_scaled_order` (they place nothing) | Recommended |
| `derivatives_instruments` | Reading markets with the key (the connector reads markets without one) | Optional |

`close_position()` uses `create_derivatives_order`, the same permission as an entry. Run `python -m ccxt_ouinex doctor --demo` first, with the demo key:
it lists the missing permissions by name.

The simple way is to tick the whole derivatives family (the ten `*_derivatives_*` and `derivatives_*` names above) plus `accounts_balances` and `wallets`,
and nothing else. Spot trading goes through the permissions of the spot order queries (create, cancel, open orders, closed orders). If one is missing, the
`PermissionDenied` message names it. `fetch_order` on a perpetual uses a direct order lookup. If your key lacks the permission for it, the connector falls
back to the order lists by itself and remembers that.

### Check the key

```bash
python -m ccxt_ouinex doctor --demo
```

With both environment variables set, the doctor signs in and tries every operation the connector needs, then lists each missing permission by name.
The write probes are real write requests aimed at an instrument or an id that does not exist: nothing is created, cancelled, closed or changed, and the
doctor reads from the answer whether the permission is missing. They run on the demo platform (`--demo`). On the live platform the doctor reads only and
prints a line saying the write permissions were not checked; add `--write-probes` to send the write probes there too:

```bash
python -m ccxt_ouinex doctor --write-probes      # live platform, write probes included
```

An answer that is neither "not found" nor a missing permission is reported as `could not be checked`, never as present.
See `troubleshooting.md` for the output.

## Demo and live platforms

The demo platform trades with play money; the live platform trades with real money. Each has its own hosts and its own keys.
A demo key works on the demo platform only, and a live key on the live platform only.

| Platform | Hosts (HTTPS and WebSocket) |
|---|---|
| Live | `live-api.ouinex.com` (account, spot) and `live-margin-api.ouinex.com` (perpetuals) |
| Demo | `demo-api.ouinex.com` and `demo-margin-api.ouinex.com` |

```python
ex.set_sandbox_mode(True)       # demo platform; leave the call out for live
print(ex.urls['api'])           # the two hosts in use
```

Call `set_sandbox_mode(True)` before the first request. On the demo platform, `maker` and `taker` are 0 because the demo charges no fee;
`options['sandboxFees'] = 'live'` keeps the live rates. `enable_demo_trading(True)` does the same as `set_sandbox_mode(True)`.
Start every new bot on the demo platform, with minimum sizes.

**One object per platform, created for it.** Do not switch an object that has already served. Make a new `ccxt_ouinex.ouinex(...)` with the demo key and call
`set_sandbox_mode(True)` on it, and another with the live key for the live platform. If you switch anyway, the connector does this:

- The session token is forgotten and the next private call signs in again, on the new hosts or with the new key. A token is never sent to another platform.
- Wallet names are read again. A name that resolved to an id on one platform is not reused on the other.
- The margin currencies and the resting limit prices it remembered are forgotten. `options['leverageBySymbol']` is yours and stays.
- The markets already loaded stay as they were, fee rates included. Call `ex.load_markets(True)` after the switch to read the markets of the new platform.
- A key works on the platform it was created on only. A demo key on the live platform (or the opposite) raises `AuthenticationError` at sign-in.

## Wallets

An account has one main wallet, `MAIN`, and any number of sub-wallets. One key reaches every wallet. Each order, balance read and position read goes
to the wallet you choose.

**One strategy may run on `MAIN`. With several strategies, give each its own sub-wallet.** The platform keeps one position per instrument and wallet
and nets everything the wallet does into it. Two strategies in one wallet share positions, stops, leverage and margin. Each wallet has its own balance
and margin pool, and its own liquidation: orders sent to a sub-wallet reserve margin in that wallet only, and the same instrument held in two wallets
is two separate positions. Do not trade a strategy's instruments by hand in its wallet.

The connector does not create sub-wallets and does not move funds between wallets: create and fund them in the Ouinex application, or through the platform's own API.

```python
for w in ex.fetch_wallets():
    print(w['id'], w['name'], w['isMain'], w['balances'].get('USDT'))   # name is None if the key cannot read wallet names
```

### Addressing a wallet

| You pass | What happens |
|---|---|
| `MAIN`, or nothing | The main wallet. No request. |
| A wallet id (UUID) | Used as is. No request. Works with any key. |
| A wallet name | The connector reads your wallets once, caches them, and uses the id it finds. The key needs the `wallets` permission. An exact name wins, then a case-insensitive match. Two wallets with the same name, or no match, raise `BadRequest`. |
| `all` | Reads only (`fetch_balance`, `fetch_positions`, orders, funding): every wallet. `create_order` refuses it. |

The platform understands ids only. The connector never sends a name: it resolves the name first, or raises `BadRequest` saying the key cannot read wallet names.

Precedence, highest first: `params['accountId']`, `params['walletId']`, `params['wallet_id']`, `options['accountId']`, `options['walletId']`, `MAIN`.
`wallet_id` is an alias of this package only; use `accountId` or `walletId` in code that must run on other CCXT implementations as well.
The connector sends the wallet id on every request. Without it, the platform answers with `MAIN` rows only, so a tool that lists positions or orders
without a wallet id does not see your sub-wallets.

```python
import os
import ccxt_ouinex

ex = ccxt_ouinex.ouinex({'apiKey': os.environ['OUINEX_API_KEY'], 'secret': os.environ['OUINEX_API_SECRET'],
                         'options': {'walletId': 'bot-btc'}})                                    # this object trades bot-btc
ex.fetch_balance({'walletId': 'all'})                                                           # sum of every wallet
ex.fetch_positions(None, {'walletId': 'all'})                                                   # every wallet; info['wallet_id'] on each
```

### What the write lock guarantees

The connector holds a lock around every write: orders of every kind, cancels and `close_position()`. Reads never wait for it.

- **One lock per API key and wallet.** Each (key, wallet) pair has its own lock. Spot and perpetual orders of the same wallet share it.
- **The lock lives in the process.** Every connector object of the process that uses that key and wallet shares it, synchronous or asynchronous.
  Two writes to the same wallet with the same key leave one at a time, whichever object or thread sends them.
- **Two keys do not share a lock.** Two keys of the same account are not queued one behind the other, even on the same wallet. Use one key per wallet (one per bot).
- **Different wallets do not wait for each other,** in the same process or not.
- **The lock does not reach another process.** Two programs that write to the same wallet are not coordinated: both can reduce or flip the same position.

The practical rule: write to each wallet from one process only, give each strategy its own sub-wallet, and give each wallet its own key. One process may drive several wallets.

```python
import os
import ccxt_ouinex

def connector(wallet, key_name, secret_name):          # one key per wallet: the keys come from two pairs of variables
    return ccxt_ouinex.ouinex({'apiKey': os.environ[key_name], 'secret': os.environ[secret_name],
                               'options': {'walletId': wallet}})

trend = connector('strategy-trend', 'OUINEX_TREND_KEY', 'OUINEX_TREND_SECRET')        # the first strategy trades in this wallet only
revert = connector('strategy-revert', 'OUINEX_REVERT_KEY', 'OUINEX_REVERT_SECRET')    # the second strategy trades in this one only
for ex in (trend, revert):
    ex.set_sandbox_mode(True)              # demo platform
    ex.load_markets()

sym = 'SOL/USD:USD'
size = trend.market(sym)['limits']['amount']['min'] * 2
trend.create_order(sym, 'market', 'buy', size, None, {'leverage': 3})
revert.create_order(sym, 'market', 'sell', size, None, {'leverage': 5})   # same instrument, other wallet: a separate position
print(trend.fetch_position(sym)['side'], revert.fetch_position(sym)['side'])
```

Safe:

- Two strategies, two sub-wallets, two keys, in one process (two objects, or two threads) or in two processes.
- Reads from any process or tool, on any wallet.

Not safe:

- Two strategies in one wallet. They net into one position and share its stops, leverage and margin.
- Two processes that write to the same wallet, for example a bot and a second bot, or a bot and a script that sends orders.
- Placing a manual order on a strategy's instrument in that strategy's wallet.

A wallet name needs the `wallets` permission on the key; a wallet id always works (see "Addressing a wallet").

## Balance

`fetch_balance(params)` reads one wallet (`walletId` as above; `'all'` sums every wallet). For each currency:

- `total` is the wallet balance, `free` is what is available for new margin, and `used` is `total - free`.
- On perpetuals (the default type), the connector reports a wallet margined in USDT under `USD`, counting 1 USDT as 1 USD. There is no `USDT`
  entry, so money is not counted twice, and `info['collateral_currency']` is `'USDT'`.
- A wallet margined in another currency (for example a wallet margined in South African rand) is reported as one entry under that currency code, with `total` equal to the
  wallet's equity. `info['margin_currency']` names it. The connector finds the margin currency from the wallet's open position or its latest order,
  and remembers it. A wallet with neither stays on the currencies it holds, and the connector looks again after `options['marginCurrencyRetryMs']`.
- If the margin view cannot be read because of a network error, timeout or rate limit, `fetch_balance` raises: it never answers in the other currency.
  If the platform refuses the read, you get the held currencies and the reason in `info['margin_balance_error']`.
- `fetch_balance({'type': 'spot'})` returns the raw currencies of the wallet, unconverted.

```python
bal = ex.fetch_balance()
print(bal['USD'])        # {'free': ..., 'used': ..., 'total': ...}
```

`fetch_wallets()` returns raw balances in `USDT` with `free`, `total` and `exposed` per currency.

## Positions

`fetch_positions(symbols=None, params={})` returns the open positions of one wallet (`walletId: 'all'` for every wallet).
`fetch_position(symbol)` returns one position, or a flat structure (`contracts` 0, `side` `None`) when there is none.

| Field | Meaning |
|---|---|
| `id` | Position id. Stops use it: `<position id>:sl`. |
| `symbol`, `side` | Unified symbol, `long` or `short`. |
| `contracts` | Size in base units. One contract is one unit of the base asset. |
| `entryPrice`, `markPrice` | Entry price. `markPrice` is the mid of the public bid and ask, in the quote currency. |
| `notional` | Size times price, in the margin currency of the position (see below). `None` if a price is missing. |
| `leverage`, `initialMargin` | Leverage and the margin the position uses. |
| `unrealizedPnl` | Floating P&L, in the margin currency. |
| `stopLossPrice`, `takeProfitPrice` | The stop levels the position carries, or `None`. |
| `liquidationPrice` | Always `None`. The connector computes no liquidation price. |
| `marginMode` | Always `cross`. |
| `info['wallet_id']` | The wallet that holds the position. |

`notional` is in the currency the position's margin and P&L are booked in (`info['margin_currency_id']`): USD for a USDT wallet,
the wallet's own currency otherwise. It is converted at the mid of the platform's FX markets, and is `None` when no price or FX market exists.
It is never expressed in another currency. `markPrice` stays in the quote currency of the product.

## Products quoted in another currency

Some products are quoted in a currency other than the settlement currency: stock indices such as `GER40/EUR:USD`, forex pairs such as `USD/JPY:USD`,
and some stocks. The connector marks them `linear False` and `inverse False`. The price, the candles and the limits stay in the quote currency,
and `contractSize` is 1.

- The platform converts every P&L, fee, funding amount and margin into the wallet's margin currency at its own rate. Each order and position carries
  that rate as `info['cross_quote_price']`, a multiplier from the quote currency to the margin currency.
  Notional in margin currency = quantity x price x `cross_quote_price`. P&L = quantity x (exit price - entry price) x `cross_quote_price`.
- Read the rate from the order (or with `fetch_quote_to_settle_rate`), not from the position row.
- USD-quoted products are converted too: the platform holds margin in USDT, so their orders carry a rate close to 1. The connector counts 1 USDT as
  1 USD, so figures can differ slightly from the platform's. The exact rate of each fill is in the order's `info`.

Before you send an order, the rate is not on the instrument. `fetch_quote_to_settle_rate(symbol)` estimates it from the platform's FX perpetuals:

```python
print(ex.fetch_quote_to_settle_rate('GER40/EUR:USD'))     # mid of EUR/USD:USD
print(ex.fetch_quote_to_settle_rate('JP225/JPY:USD'))     # 1 / mid of USD/JPY:USD
print(ex.fetch_quote_to_settle_rate('BTC/USD:USD'))       # 1.0, no request
rates = ex.fetch_quote_to_settle_rates(['GER40/EUR:USD', 'JP225/JPY:USD'])   # several markets, one price request
```

The rate is the mid of the FX market, an estimate made before the order. When the FX market has no usable bid and ask (it is closed at weekends),
the connector uses the close of its latest hourly candle, if that candle is not older than `options['settleRateMaxAgeHours']`;
`ex.settle_rate_source(symbol)` tells you which source was used. Rates are cached for `options['settleRateTtl']` seconds.
With no rate available, the call raises `ExchangeNotAvailable`, and with no FX market for the pair it raises `NotSupported`. A rate is never guessed.
`fetch_quote_to_settle_rates` leaves out a market whose rate cannot be read.

## Funding

`fetch_funding_history(symbol=None, since=None, limit=None, params={})` returns the funding rows of one wallet. The default window is the last 7 days.
Each row has `symbol`, `code`, `timestamp`, `datetime`, `id` and `amount`. The sign is the trader's: negative means you paid, positive means you received.
The connector sums funding rows only, counts a row once even when the platform returned it twice, and reads a long window in 3-day tiles
(see `orders.md`). A `since` older than `options['maxHistoryDays']` is moved to that bound. Funding rows of recent tiles are re-read on each call;
rows of tiles that ended more than `options['historyCacheMinutes']` minutes ago are kept in the process.

The current rate is public in `market['info']['funding_data']` (`long_funding_rate`, `short_funding_rate`, which have opposite values).
Treat the funding rows as the record, and check the sign of the rate against a row before you build on it. There is no public funding history,
and no funding-rate method: `fetch_funding_rate`, `fetch_funding_rates` and `fetch_funding_rate_history` are not supported.

## Fees

- `order['fee']` is `{'cost': ..., 'currency': ...}` in the currency the platform booked the order in (USDT is shown as `USD`).
  A filled perpetual order for which the platform booked no fee reads `{'cost': 0.0, ...}`; an order that filled nothing reads `None`.
  `order['fees']` lists every fee row on spot, where a fee can be charged in the base currency.
- When the stop of a position closes it, the closing order carries its real fee if the platform lists one. If it lists none and the product class
  charges a commission, the connector estimates the fee as rate x quantity x price and sets `info['fee_estimated']` to `True`.
- Each market carries the rate of its product class in `market['taker']` and `market['maker']`. The rate your account pays depends on its fee group and
  level. The official schedule and the levels are on https://ouinex.com/en/fees. `describe()['fees']['trading']['tierBased']` is `True`.
- `options['takerFee']` and `options['makerFee']` override the rate on every market. On the demo platform, `maker` and `taker` are 0.

```python
for symbol in ('BTC/USD:USD', 'GER40/EUR:USD', 'ETH/USDT'):
    market = ex.market(symbol)
    print(symbol, market['info'].get('class'), 'taker', market['taker'], 'maker', market['maker'])
```

## Margin and liquidation

Margin is cross, at the level of the wallet. All the positions of a wallet share one margin pool, so a loss on one position uses the margin of the others.
A sub-wallet has its own pool.

What the connector exposes: `initialMargin` and `leverage` of each position, the wallet balance, and `free` margin in `fetch_balance`.
What it does not expose: a liquidation price (`liquidationPrice` is always `None`), a maintenance margin, a margin ratio, or the platform's margin-call
and liquidation levels. It computes none of them. The platform applies its own rules, and may change them. Check the current rules in your Ouinex account
before you size a bot.

- Keep a wide margin: modest leverage, a stake well below the wallet balance, and few simultaneous positions.
- With several strategies, use one wallet each, so one strategy's losses do not use another's margin.
- A manual position on another instrument of a bot's wallet is allowed, but it shares that wallet's margin pool.
- A bot that stops does not close its positions. Positions stay on the platform with the stops they carry. Run bots under a supervisor and
  monitor them. Use the position's own stop as a safety net, not a standalone stop order (see `orders.md`).
