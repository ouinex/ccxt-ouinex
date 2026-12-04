# Troubleshooting

Start with the doctor. It checks your install, the platform, your clock, your key and one wallet in one command, and it never creates, cancels or changes
anything:

```bash
python -m ccxt_ouinex doctor --demo      # the demo platform; without --demo, the live platform (reads only)
```

Many messages from the connector begin with the fix in plain words and keep the platform's own text after `Platform answer:`.
Every exception is a CCXT class (`import ccxt`), except one: `TokenRefused` is defined by the connector, in `ccxt_ouinex/base.py`, and extends
`AuthenticationError`. Import it with `from ccxt_ouinex.base import TokenRefused`; catching `AuthenticationError` catches it too. The sections below cover the exceptions, the doctor, installation, the network and the clock.
Order behavior is in `orders.md`, keys and wallets in `account.md`, options in `options.md`.

## Exceptions

When the state of an order is unknown (any `NetworkError`, `RequestTimeout` or `AuthenticationError` during a write): after a network failure the connector
never sends an order a second time. It looks the order up and returns it with `info['recovered'] = True` when it finds it. When it does not, the error says
the state is unknown: read your open orders and positions (`fetch_open_orders`, `fetch_positions`) before you send anything again.

When an order raises `InvalidOrder`, go in this order:

1. Read the start of the message. It begins with the fix, in plain words.
2. Read the platform's answer that the message quotes after the fix. It says what the platform refused.
3. Check the amount: the market's minimum (`limits['amount']['min']`) and step (`precision['amount']`), then the leverage against `limits['leverage']`.
4. Check the side, and the level of the stop: a long's stop-loss is below the market, its take-profit above; a short's the opposite.
5. Check the distance of a limit price or stop level from the market, then send the order again.

| Exception | Typical message | Cause | What to do |
|---|---|---|---|
| `ArgumentsRequired` | `needs params.leverage (or set_leverage(), or options.defaultLeverage)` | No leverage was given. Leverage is required on every order. | Pass `params['leverage']`, call `set_leverage()`, or set `options['defaultLeverage']`. |
| `ArgumentsRequired` | `limit orders need a price`; `needs params.slicesConfig ... or params.distribution`; `params.frequency is missing` | A required argument or parameter is missing. | Add it. The message names it. |
| `InvalidOrder` | `leverage 2.5 is outside the bounds of ...`; `leverage must be a whole number` | Leverage is outside the instrument's range or not an integer. | Use a whole number inside `market['limits']['leverage']`. |
| `InvalidOrder` | `the amount is below the market's minimum`; `the amount is not a multiple of the market's step` | Amount below `limits['amount']['min']` or off the step. | Round with `ex.amount_to_precision(symbol, amount)`. |
| `InvalidOrder` | `the price, stop loss or take profit is too close to the market` | The level is closer than the instrument's minimum distance. Nothing executed. | Move it further away. See `orders.md`. |
| `InvalidOrder` | `reduceOnly order ... but no open position`; `reduceOnly ... would add to it, not reduce it` | A reduce-only order with no position, or on the position's own side. | Check `fetch_positions`. |
| `InvalidOrder` | `Leverage mismatch`; `Leverage cannot be changed` | The order's leverage differs from the open position's. | Reductions use the position's leverage automatically. For an add, send the position's leverage. |
| `InvalidOrder` | `timeInForce IOC is not available on a perpetual`; `postOnly is not available on a perpetual` | Perpetual orders are good-till-cancelled and have no post-only. | Leave both out. |
| `InvalidOrder` | `... is on the CLOSING side of your open long position` | A standalone stop, TWAP, iceberg, scaled or OTO order on the closing side. | Use `stopLossPrice`, `close_position()`, or `allowClosingSide`. See `orders.md`. |
| `InvalidOrder` | `... is already through the market (bid ..., ask ...)` | A protective level the market has already reached. | Choose a level ahead of the market. |
| `InvalidOrder` | `these params are different orders and cannot be combined` | Parameters of different order kinds in one call. | Send them as separate orders. |
| `InsufficientFunds` | `the wallet does not have enough free margin for this order` | Not enough free margin in that wallet. | Lower the amount or leverage, add funds, or check `walletId`. A funded account that shows `available 0` means the order went to the wrong wallet. |
| `OrderNotFillable` (subclass of `InvalidOrder`) | `Not enough liquidity`; `Couldn't get an average price`; `Could not find ask or bid` | A market order found no depth or no quote. | Retry later. |
| `MarketClosed` | `this market is closed or trading is disabled on it` | The instrument is not trading (CFD session closed). | Wait for the session, or trade another market. |
| `OrderNotFound` (subclass of `InvalidOrder`) | `Margin order not found`; `Failed to find open margin order`; `Margin position not found` | Unknown id, or a position that is no longer open. | Check the id. For a stop entry, pass `params['trigger'] = True`. On spot, a just-placed order may not be listed yet: retry. |
| `PermissionDenied` | `your API key lacks the permission 'wallets'` | The key lacks the permission the message names. | Tick it on the key, or create a new key. `doctor` lists every missing one. |
| `AuthenticationError` | `API_KEY_ERROR: INVALID_SECRET`; `the session token was refused during a mutation: signed in again` | Wrong, disabled or expired key or secret, or a demo key on the live platform (or the opposite). A refused session token during a write. | Check the key, secret and platform. After a refused write, read orders and positions before retrying. |
| `TokenRefused` (subclass of `AuthenticationError`, defined by the connector) | `the platform refused the session (HTTP 401)` | The session token was condemned. The connector signs in again, and replays a read once. | If it persists, check the key, its expiry and the IP allow-list. |
| `RateLimitExceeded` | `too many requests: the platform protects itself against bursts` | The platform's burst protection turned the request away. Nothing was executed. | Slow down, keep `rateLimit` at 250 ms or more, use fewer pairs, and try again in a minute. |
| `OperationRejected` | `the platform rejected this request because another request on the same wallet was in progress` | Two requests reached the same wallet at nearly the same moment and the platform turned one away. Never resent. | Read open orders and positions, then send again if it is not there. Write to each wallet from one process only. |
| `RequestTimeout` | `the platform did not finish this request because another request on the same wallet was in progress: the outcome is unknown` | The same collision, but the platform does not say whether the request was applied. A write is handled like a network cut: the connector reads the lists, returns the order if it finds it, and never sends again. | Read open orders and positions before sending again. Write to each wallet from one process only. |
| `ExchangeNotAvailable` | `HTTP 503`; `Oracle price not found`; `stuck in requested status`; `no bid / ask for ... (market closed?)` | A platform-side or temporary condition. | Try again in a few minutes. |
| `BadRequest` | `no sub-wallet is called ...`; `several wallets are called ...`; `this API key cannot read wallet names` | The wallet name does not resolve, is ambiguous, or the key cannot read names. | Use the exact name or the id from `fetch_wallets()`, or add the `wallets` permission. |
| `BadRequest` | `unsupported timeframe`; `options.ohlcvVolume must be None...`; a GraphQL schema error | An invalid argument, option or request shape. | Fix the argument. A schema error at `load_markets` can mean the platform changed a field: update the package. |
| `BadRequest` | `walletId 'all' is for reads: name ONE wallet` | `all` on a write. | Name one wallet. |
| `BadSymbol` | `found no price for ...`; `leverage exists on perpetual markets only` | An unknown symbol, or a perpetual-only call on a spot symbol. | Use a symbol from `ex.markets`. |
| `NotSupported` | `the stop of a position closes the WHOLE position`; `Ouinex margin is cross per wallet`; `CONDITIONAL_ORDERS_DISABLED`; `OTO orders are currently disabled` | A feature the platform or the connector does not offer. | Use the alternative the message names. |
| `NotSupported` | `fetch_order_book() needs the websockets package` | `websockets` is missing. | `pip install "websockets>=12"`. |
| `NetworkError`, `RequestTimeout` | `... state UNKNOWN after ...: it is NEVER sent again` | The connection dropped during `create_order`. The order may exist. | Read open orders and positions. See "After a network failure" in `orders.md`. |
| `ExchangeError` | the platform's text | An error the connector does not map. Also a refused IP, or a refused key whose answer carries no code. | Read the message: it starts with the fix when one is known. |

A `PermissionDenied` or refused key message with `PERMS_GUARD_RESTRICT_ABSENT <name>` names the exact permission to add.

`OrderNotFound` and `OrderNotFillable` are subclasses of `InvalidOrder`, so `except ccxt.InvalidOrder` catches them as well. `MarketClosed` is a subclass of
`OperationRejected`, `PermissionDenied` and `TokenRefused` are subclasses of `AuthenticationError`, and `RateLimitExceeded`, `RequestTimeout` and
`ExchangeNotAvailable` are subclasses of `NetworkError`. Put a subclass before its parent class in a chain of `except` clauses. The full example, with the
refusals before the unknown states, is in "After a network failure" in `orders.md`.

## Common situations

- **`fetch_balance` is smaller than the account total in the Ouinex application.** `fetch_balance` covers one wallet, `MAIN` by default. Set `walletId`, or pass
  `{'walletId': 'all'}` for the sum of every wallet. The raw rows of every wallet are in `info`.
- **Positions, orders or funding of a sub-wallet do not show up in another tool.** The platform answers a list asked without a wallet id with `MAIN` rows only.
  The connector always sends the wallet id; tools that list without it cannot see your sub-wallets.
- **`Not enough margin ... available 0 < required ...` on a funded account.** The order went to the wrong wallet, or a wallet name was sent where an id is
  expected. The connector resolves names itself: check `fetch_wallets()` for the id, and the `walletId` you pass.
- **A standalone stop order opened a position.** A standalone stop order is not cancelled when its position closes, and with no position it opens one when it
  triggers. Use the position's own stop for protection, and cancel resting stop orders by id. See `orders.md`.
- **A resting limit exit opened a position the other way.** A limit exit is not reduce-only once it rests. If the position closed first, the order filled on
  a flat wallet. Use market exits, and cancel resting exits when the position is gone.
- **A stop is refused as `through the market`.** A long's stop-loss must be below the bid, and a short's above the ask. Read a fresh price and set the level
  again.
- **A stop or limit price is refused as `too close to the market`.** Each instrument has a minimum distance from the market. Nothing was executed.
  Move the level further away.
- **`fetch_order` raises `OrderNotFound` right after a spot market order.** The order is not listed yet. Retry every second or two, by id.
- **`fetch_ohlcv` returns fewer bars than `limit`.** The market was closed for part of the window, or the history has gaps. Page forward with
  `since = last_timestamp + timeframe`.
- **A candle volume or a `last` price is `None`.** The platform publishes neither. Use `options['ohlcvVolume']` and `options['tickerLast']` for tools that
  need a number.
- **`RequestTimeout` during `create_order`.** The order may exist. Read open orders and positions, and look for `info['recovered']`. Never resend without
  reading.
- **`AuthenticationError` right after a write.** The session token was refused during the write. The connector signed in again and did not replay it. Read the
  order and position state, then decide.
- **Freqtrade: `the wallet already holds a position on ...`.** With the platform stop on, the bot refuses to open a trade on a pair its wallet already holds.
  Close that position, or give each bot its own wallet.
- **Freqtrade: the strategy never exits through `custom_exit`.** Freqtrade calls it only when `use_exit_signal` is `True`.
- **Freqtrade: the strategy never trades.** It tests `volume > 0`, and the platform publishes no volume.
- **Freqtrade: `does not support fetching mark/index/funding_rate candles`.** Expected: the platform has no mark price, index price or funding history.
- **`ccxt.ouinex` does not exist.** The package is not installed in this environment, or the start-up hook is off. Import `ccxt_ouinex` first, or call
  `ccxt_ouinex.register()`.

## Doctor output

The doctor prints one line per check: `OK`, `WARN` or `FAIL`. Each `WARN` and `FAIL` is followed by a line that says what to do.
The exit code is 0 when nothing fails and 1 when any check fails. Public checks run without a key. The key, permission and wallet checks run only when both
`OUINEX_API_KEY` and `OUINEX_API_SECRET` are set.

| Line | Meaning and what to do |
|---|---|
| `OK Python 3.x` / `FAIL Python 3.x (the connector needs >=3.10)` | Install a newer Python and reinstall in a virtual environment built with it. |
| `OK ccxt 4.5.x (supported: >=4.5.66,<4.6)` | CCXT is in the supported range and a tested version. |
| `WARN ccxt ...: inside the supported range but not a tested version` | Pin the tested one: `pip install "ccxt==4.5.89"`. |
| `WARN ccxt ... is outside the supported range` | Install a supported version, for example `pip install "ccxt>=4.5.66,<4.6"`. |
| `OK ccxt-ouinex (the connector) 0.9.x` | The connector version. |
| `OK Freqtrade: not installed` / `WARN Freqtrade ... (tested: 2026.9)` | Only the adapter needs Freqtrade. Install the tested version with `pip install "ccxt-ouinex[freqtrade]"`. |
| `OK ccxt.ouinex and ccxt.async_support.ouinex resolve` | Registration works. |
| `WARN ... resolve, but the start-up hook is not active` | The bare `freqtrade` command will not know Ouinex. Reinstall non-editable in the environment Freqtrade runs in, or use `freqtrade-ouinex`. |
| `WARN ccxt.ouinex does not resolve` | The automatic registration is off. Unset `CCXT_OUINEX_NO_AUTOREGISTER`, or call `ccxt_ouinex.register()`. |
| `WARN your ccxt includes Ouinex natively` | Your CCXT ships its own Ouinex class. The package may no longer be needed. Nothing was changed. |
| `OK platform live (host, host): N markets loaded in X s` / `FAIL platform ...: the public markets could not be loaded` | A FAIL means no answer: check your connection, proxy or firewall (HTTPS to the two platform hosts), maintenance, then retry. |
| `OK WebSocket (wss) to host:443: public order book ... read` | `fetch_order_book` works. |
| `FAIL WebSocket (wss) to host:443 failed` | A network or proxy blocks WebSocket. Allow it, or use another network. `fetch_order_book` and the Freqtrade order book need it. |
| `FAIL WebSocket: the order book needs the websockets package` | `pip install "websockets>=12"`. |
| `OK clock: +0.4 s from the platform` / `WARN clock: your computer is ... away` | Turn on automatic time (NTP). A wrong clock breaks sessions and time windows. |
| `OK no key: public checks only` | Set both variables to check a key. The doctor stops here with exit code 0. |
| `WARN only one of OUINEX_API_KEY and OUINEX_API_SECRET is set` | Set both. Private checks were skipped. |
| `FAIL sign-in refused (...)` | The key or secret is wrong, disabled or expired, was created on the other platform (a key only works on the platform it was created for: check which one you created it on), or the IP is not on the key's allow-list. |
| `OK permission for <operation>: ... (REQUIRED)` | The permission is present. |
| `FAIL MISSING permission for ... (REQUIRED)` | Tick the permission the line names, or create a new key. See `account.md`. |
| `WARN MISSING permission for ... (RECOMMENDED)` | Optional features are limited. Missing `update_open_derivatives_position` means the platform refuses every position stop, and Freqtrade's stop on the exchange fails. |
| `WARN permission for ... could not be checked` | Network, rate limit or session trouble, or an answer the check does not recognise. Run the doctor again; if it persists, send the report. |
| `WARN write permissions were NOT checked` | On the live platform the doctor reads only. Run it with `--demo` and a demo key, or add `--write-probes` to send the write probes to the live platform (they aim at a target that does not exist; nothing is created or changed). |
| `OK wallet MAIN: balance ...` / `OK wallet MAIN: N open positions` | The wallet is readable. Read only. |
| `FAIL wallet ...: the balance could not be read` | Use the exact wallet name or id (`fetch_wallets()` lists them), or drop `--wallet` to use `MAIN`. A name needs the `wallets` permission. |
| `OK requests made by the doctor: N in X s` | A full run is about 25 requests. A `WARN` here is unexpected: send the report to desk@ouinex.com. |

`--report report.txt` also writes the results as plain text with versions, your operating system, timings and the masked error texts.
It holds no key, secret or token. It does hold your wallet balance and position count, so read it before you share it.

## Installation problems

- **CCXT outside the supported range.** The connector supports `ccxt>=4.5.66,<4.6` and overrides CCXT internals, so a new minor line is refused until it has
  been tested. A bare `pip install ccxt-ouinex` installs the newest CCXT 4.5.x it finds, which may not be a version listed as tested. Install the tested
  combination: `pip install ccxt-ouinex "ccxt==4.5.89"`.
- **A version that was not tried.** `WARN ... inside the supported range but not a tested version` means it should work but has not been exercised. Pin the
  tested one.
- **Python.** The connector needs Python 3.10 or newer. Freqtrade 2026.9 declares 3.11 or newer. If `freqtrade-ouinex` cannot import Freqtrade, it prints
  `freqtrade-ouinex needs Freqtrade ... : pip install 'ccxt-ouinex[freqtrade]'`. Install the extra in the same environment.
- **The start-up hook is disabled.** `CCXT_OUINEX_NO_AUTOREGISTER` set to anything but empty, `0`, `false` or `no` disables it. Then `ccxt.ouinex` does not
  exist unless your code calls `ccxt_ouinex.register()` (importing `ccxt_ouinex` also registers it), and Freqtrade reports `Exchange "ouinex" is not known
  to the ccxt library`. Unset the variable, or use `freqtrade-ouinex`. Check with `pip show ccxt-ouinex` and `which freqtrade` in the same environment. Do
  not patch Freqtrade or CCXT.
- **Editable installs.** If an editable install does not place the two start-up files, run a normal `pip install` or use `freqtrade-ouinex`.
- **Environments that embed their own CCXT.** OctoBot ships a CCXT fork as the `octobot-ccxt` distribution, which provides the `ccxt` module.
  In an OctoBot environment, install with `pip install --no-deps ccxt-ouinex` so that pip does not pull the upstream `ccxt` over the fork.
  The official Freqtrade Docker image keeps its own Python and CCXT (4.5.84 in the 2026.9 image), and the connector accepts that version.
- **Tools that cast volume with `float()`** (OctoBot, Superalgos, bt-ccxt-store) fail on a `None` volume: set `options['ohlcvVolume']` to `'nan'` or `0`.
  Tools that read `last` need `options['tickerLast'] = 'mid'`. Tools that call `set_leverage` and `set_margin_mode` work: both are emulated, cross margin only.
- **`ModuleNotFoundError: websockets`.** Install `websockets>=12`. It is a dependency of the package, so this means a partial install.

## Proxy, firewall and WebSocket

- Allow outbound HTTPS to the platform hosts (`live-api.ouinex.com` and `live-margin-api.ouinex.com`, or the `demo-` hosts), and outbound `wss` to the
  margin host. Only `fetch_order_book` and the Freqtrade order-book pricing use the WebSocket. Everything else is HTTPS.
- If `doctor` shows `FAIL WebSocket`, the network or a proxy blocks `wss`. The rest of the connector still works.
  Without `fetch_order_book`, price Freqtrade entries and exits from the ticker (`use_order_book: false`).
- A burst of requests can reset the connection, or be answered with a plain-text or HTML error page. The connector raises
  the matching exception with the text redacted. Slow down and keep the default pace.
- Requests carry your session token. Never share raw debug logs or screenshots. The connector masks the key, secret and token in `verbose` output and in
  exception texts, but it cannot mask what your own code prints.

## Clock

The connector signs in with the key and secret and signs no request with a timestamp, so it needs no nonce or time adjustment. A clock that is far off still
disturbs sessions and the time windows of history reads. `fetch_time()` returns the platform's time with a resolution of one second. The doctor warns when
your computer is more than 5 seconds away from it. Turn on automatic time (NTP) in your system settings.

## Reporting a problem

Run `python -m ccxt_ouinex doctor --report report.txt` and send `report.txt` to desk@ouinex.com. For a bot run, also send `freqtrade show-config`, which masks credentials.
Never send an API key or secret. If one leaves your machine, delete it in your account settings and create a new one.
