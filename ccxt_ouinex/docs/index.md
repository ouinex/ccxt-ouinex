# ccxt-ouinex guides

`ccxt-ouinex` is a CCXT connector for the Ouinex exchange. It is published by Ouinex and is not part of the CCXT project.
It trades perpetuals on crypto, forex, metals, commodities, indices and stocks, and spot markets, in cross margin.
The same API is available synchronously (`ccxt_ouinex.ouinex`) and asynchronously (`ccxt_ouinex.async_support.ouinex`).
Public market data needs no key. Private calls need an API key with trading and read permissions only, never withdrawal.
It sends market and limit orders, stops carried by positions, trailing stops, OTO, TWAP, iceberg and scaled orders, and reads balances, positions and history.
An adapter lets Freqtrade trade the perpetuals. `python -m ccxt_ouinex doctor` checks your install, platform, clock, key and wallet.
Orders are never sent twice: after a network failure the connector reads the state and tells you, instead of resending.
You are responsible for every order your code or bot sends. Start on the demo platform, with minimum sizes, on money you can afford to lose.
Nothing here is investment advice.

## The guides

- `account.md`: read this when you create an API key, switch between the demo and live platforms (use one object per platform), use wallets, or read balances, positions, funding and fees.
- `orders.md`: read this when you send, protect, read or cancel orders: leverage, stops, OCO, OTO, TWAP, iceberg, scaled orders, spot, network failures.
- `market-data.md`: read this when you look up symbols, tickers, the order book, candles, the platform clock, rate limits, or use the async class.
- `freqtrade.md`: read this when you run Freqtrade on Ouinex: install, configuration, dry-run to live, the stop on the exchange, Docker.
- `troubleshooting.md`: read this when something fails: exceptions, doctor output, installation, proxies and firewalls, clock.
- `options.md`: read this when you need the name, type, default or effect of an option, a setting or an environment variable.

List the guides with `python -m ccxt_ouinex docs`, and print one with `python -m ccxt_ouinex docs orders`.
The folder that holds them is printed by `python -m ccxt_ouinex docs --path`.

## For AI assistants

Start here, then read only the guide and section that match the request:

| The user asks for... | Read |
|---|---|
| An installation or a check of the setup | `troubleshooting.md`, "Installation problems" and "Doctor output" |
| An API key, its permissions, the demo or the live platform (one object per platform; do not switch an object that has served) | `account.md`, "Create an API key" and "Demo and live platforms" |
| Wallets, or several strategies | `account.md`, "Wallets" |
| Balance, positions, funding or fees | `account.md`, "Balance", "Positions", "Funding", "Fees" |
| Symbols, prices, the order book or candles | `market-data.md`, "Symbols and platform ids", "Tickers", "Order book", "Candles" |
| To send, read or cancel an order | `orders.md`, "create_order", "Leverage", "Read orders" |
| A stop-loss, a take-profit or a trailing stop | `orders.md`, "Stops: two different things" |
| To reduce or close a position | `orders.md`, "Reduce and close" |
| TWAP, iceberg, scaled, OTO or OCO orders | `orders.md`, "Advanced orders" |
| What to do after a timeout or a network error | `orders.md`, "After a network failure" |
| Spot trading | `orders.md`, "Spot" |
| Freqtrade | `freqtrade.md` |
| An exception or a refusal explained | `troubleshooting.md`, "Exceptions" |
| The name, default or effect of an option | `options.md` |

Rules:

1. Install the combination that was tried: `pip install ccxt-ouinex "ccxt==4.5.89"`. With Freqtrade: `pip install "ccxt-ouinex[freqtrade]"`.
2. Start on the demo platform: `ex.set_sandbox_mode(True)` with a demo key and minimum sizes. Go live only when the user asks, with a live key.
3. Never put a key in a file, in code or in output. Read `OUINEX_API_KEY` and `OUINEX_API_SECRET` from the environment; never ask for a secret.
4. Never send an order, even a test order, and never run `doctor` with a key set, without the explicit agreement of the user.
5. Never tick a withdrawal, transfer or conversion permission on a key.
6. Leverage is mandatory on every perpetual order, and it must be a whole number inside `market['limits']['leverage']`. Give it as `params['leverage']`, or with
   `set_leverage(n, symbol)`, or as `options['defaultLeverage']`, in that order of precedence.
7. Protect an open position with `stopLossPrice` / `takeProfitPrice` on its closing side. Use `triggerPrice` (a standalone stop order) for entries only.
8. After any reduction or any stop move, read the position again with `fetch_position` and check its size and its stop levels.
9. After a network failure the connector never sends an order a second time. It looks the order up and returns it with `info['recovered'] = True` when it
   finds it. When it does not, the error says the state is unknown: read your open orders and positions (`fetch_open_orders`, `fetch_positions`) before you
   send anything again.
10. TWAP durations are in milliseconds: 10 minutes is `600000`.
11. In Freqtrade, `dry_run` and `demo_trading` exclude each other: a dry run needs no key, the demo needs a demo key and `"dry_run": false`.
12. Use unified symbols such as `BTC/USD:USD`. Do not guess a symbol: look it up in `ex.markets`. Give each strategy its own wallet and its own key, and write to each wallet from one process only.
13. Verify an installation with `python -m ccxt_ouinex doctor --demo` (the same command: `ccxt-ouinex doctor --demo`): exit code 0 and no `FAIL` line.
    Without a key it runs the public checks; with a key set, it lists missing permissions (on the live platform, reads only unless `--write-probes` is given).
