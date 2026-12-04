# Freqtrade

`ccxt-ouinex` includes an adapter that lets Freqtrade trade the Ouinex perpetuals: crypto, forex, metals, commodities, indices and stocks,
in cross margin, in dry-run, in backtests and for real. The adapter is futures only. Spot is not available through Freqtrade.
Order details are in `orders.md`, wallets and keys in `account.md`, errors in `troubleshooting.md`, options in `options.md`.

> **Two modes, never together.** The dry run (`"dry_run": true`) and the demo (`"demo_trading": true`, with `"dry_run": false`) are two distinct modes.
> Freqtrade refuses a configuration that sets both. The dry run needs no key, the demo needs a demo key, and the live platform needs a live key
> with neither flag set to true.

## Install

```bash
python3.13 -m venv .venv && . .venv/bin/activate
pip install "ccxt-ouinex[freqtrade]"
```

The extra installs `freqtrade==2026.9` and `ccxt==4.5.89`, the combination the adapter is built and tested with.
Freqtrade 2026.9 declares Python 3.11 or newer, and the adapter was tested on Python 3.13. The connector alone needs Python 3.10 or newer.

Do not upgrade Freqtrade or CCXT on their own. The adapter overrides Freqtrade internals (stop handling, order creation, the market view),
and the connector overrides CCXT internals. The pins mark what has been tested. Upgrade by installing a new release of `ccxt-ouinex`.
Install the package in the same environment as Freqtrade.

## How Freqtrade finds the exchange

Freqtrade accepts an exchange only if CCXT lists it and a Freqtrade class exists for it. The package installs a small file pair next to itself
(`ccxt_ouinex_autoload.pth` and `ccxt_ouinex_autoload.py`). Python runs it at start and it installs an import hook. The hook imports nothing at start.
When `ccxt` has finished importing, it registers `ccxt.ouinex` and `ccxt.async_support.ouinex`. When `freqtrade.exchange` has finished importing,
it registers the Freqtrade class. Once the package is installed in the environment of Freqtrade, the plain `freqtrade` command knows the
exchange `ouinex`. You do not patch Freqtrade or CCXT, and the hook changes no other import.

If the hook is disabled (`CCXT_OUINEX_NO_AUTOREGISTER=1`) or not installed, use `freqtrade-ouinex` instead. It is the same Freqtrade command,
run after registering the exchange explicitly. From your own Python, call `from ccxt_ouinex.freqtrade_ouinex import register; register()`
before Freqtrade builds its exchange. Check the setup with `python -m ccxt_ouinex doctor`.

## A complete configuration

This is a dry-run configuration. It needs no key. Pass the strategy on the command line with `--strategy`.

```json
{
    "dry_run": true,
    "dry_run_wallet": 1000,
    "trading_mode": "futures",
    "margin_mode": "cross",
    "stake_currency": "USD",
    "stake_amount": 100,
    "tradable_balance_ratio": 0.99,
    "max_open_trades": 3,
    "fiat_display_currency": "",
    "timeframe": "15m",
    "futures_funding_rate": 0,
    "cancel_open_orders_on_exit": false,
    "unfilledtimeout": {"entry": 2, "exit": 2, "unit": "minutes"},
    "order_types": {
        "entry": "market",
        "exit": "market",
        "emergency_exit": "market",
        "force_exit": "market",
        "force_entry": "market",
        "stoploss": "market",
        "stoploss_on_exchange": true
    },
    "entry_pricing": {
        "price_side": "other",
        "use_order_book": true,
        "order_book_top": 1,
        "price_last_balance": 0.0,
        "check_depth_of_market": {"enabled": false, "bids_to_ask_delta": 1}
    },
    "exit_pricing": {
        "price_side": "other",
        "use_order_book": true,
        "order_book_top": 1
    },
    "exchange": {
        "name": "ouinex",
        "key": "",
        "secret": "",
        "ccxt_config": {"options": {"walletId": "MAIN"}},
        "pair_whitelist": ["BTC/USD:USD", "ETH/USD:USD", "SOL/USD:USD"],
        "pair_blacklist": []
    },
    "pairlists": [{"method": "StaticPairList"}],
    "internals": {"process_throttle_secs": 15},
    "bot_name": "ouinex_paper",
    "initial_state": "running"
}
```

### Field by field

| Field | Value | Why |
|---|---|---|
| `dry_run` | `true` | Paper trading with live prices. Set `false` only after a dry run, with a key in the environment. |
| `trading_mode`, `margin_mode` | `futures`, `cross` | The only pair the adapter supports. `isolated` is refused: margin is cross, per wallet. |
| `stake_currency` | `USD` | Perpetuals are named `BASE/USD:USD` and settle in USD. The platform holds margin in USDT, and the connector counts it as USD. |
| `stake_amount` | `100` | Margin put into each trade. Notional is the stake times the leverage that the strategy's `leverage()` returns. |
| `tradable_balance_ratio` | `0.99` | Lower it on a real account to keep free margin. |
| `timeframe` | `15m` | Available: `1m 5m 10m 15m 30m 1h 4h 8h 1d 1w 1M`. |
| `futures_funding_rate` | `0` | The platform publishes no funding history, so backtests use this value. Funding is ignored in backtests. |
| `order_types` | all `market` | Market orders are the supported path. A resting limit exit is not reduce-only on the platform (see "The stop on the exchange"). |
| `order_types.stoploss_on_exchange` | `true` | Sets the position's own stop-loss on the platform. Set `false` to let Freqtrade watch the price itself. |
| `unfilledtimeout` | 2 minutes | Set `exit` whenever an exit can be a limit order: no stop is set while a limit exit rests. |
| `entry_pricing`, `exit_pricing` | `other`, order book | Prices from the order book, not the ticker. The book is a one-shot WebSocket read, so outbound `wss` must be open. |
| `exchange.name` | `ouinex` | |
| `exchange.key`, `exchange.secret` | empty | Never in the file. Use the environment (below). |
| `exchange.ccxt_config.options.walletId` | `MAIN` | The wallet this bot trades: `MAIN`, a wallet id, or a name if the key may read wallets. |
| `exchange.pair_whitelist` | `BASE/USD:USD` | Perpetuals quoted in USD, and products quoted in another currency (below). |
| `pairlists` | `StaticPairList` | Volume-based pairlists cannot work: the platform publishes no volume. |
| `internals.process_throttle_secs` | `15` | Loop period. It must sit under `internals`: at the top level, Freqtrade ignores it and loops every 5 seconds. |
| `fee` | absent | Leave it out. Without it, the adapter uses each market's own rate. A `fee` in the config overrides every market, in demo and live too. |
| `db_url` | absent | Freqtrade then keeps one database file for dry-run and another for live. A `db_url` you set is used in both modes: give it a different file when you switch. |

`ccxt_config` reaches both the synchronous object that sends orders and the asynchronous one that downloads candles.
At start the bot logs `Ouinex wallet used by this bot: <id>`. In live mode, a wrong wallet name, or a name the key cannot read, stops the bot at start-up
rather than at the first order. `walletId: "all"` is refused at start-up.

### Pairs quoted in another currency

Pairs such as `GER40/EUR:USD` and `JP225/JPY:USD` trade with `stake_currency` set to `USD`. Their prices, candles, entry and exit rates, and stop-loss
stay in the quote currency (EUR, JPY). The adapter shows Freqtrade a patched view of these markets that carries the quote-to-USD rate as the contract
size, so stakes, profit and fees come out in USD. Profit and fees are exact for the rate in use.

- The view is rebuilt on every market reload (`markets_refresh_interval`) with fresh rates.
- A market whose rate cannot be read is left out, with one warning that names it. No rate is guessed.
- A trade keeps its rate. The rate of a pair is pinned from its first entry order until the pair is flat, in `user_data/ouinex_quote_rates_dry_run.json`
  or `ouinex_quote_rates_live.json`. Keep that file with the trades database. If you delete it while a trade is open, the exit uses the current rate.
- A backtest values the whole history at the rate read at load time, so a long USD curve on these pairs is an estimate.

## Dry-run, demo, then live

1. **Dry-run.** `"dry_run": true`, no `demo_trading`, no key. Run it for days, not minutes. Funding fees are not simulated in dry-run (a warning says so),
   and the liquidation price is an estimate of the adapter, not the platform's. Create the user directory once, before the first command:

```bash
freqtrade create-userdir --userdir user_data
freqtrade list-markets --config config.json --trading-mode futures
freqtrade trade --config config.json --strategy OuinexMinimal
```

2. **Demo.** Set `"dry_run": false`, add `"demo_trading": true` under `exchange`, and use a key made on the demo platform. The switch is Freqtrade's
   own: it sends orders, balance reads and candle downloads to the demo hosts, with zero fees. The orders are real orders of the demo platform, so
   `dry_run` is `false`; Freqtrade does not combine `demo_trading` with `dry_run`. A top-level `sandbox` field is not read by Freqtrade.
   Give the demo its own `db_url`.

```bash
read -rs FREQTRADE__EXCHANGE__KEY && export FREQTRADE__EXCHANGE__KEY       # silent input: the value stays out of the shell history
read -rs FREQTRADE__EXCHANGE__SECRET && export FREQTRADE__EXCHANGE__SECRET
export OUINEX_API_KEY="$FREQTRADE__EXCHANGE__KEY" OUINEX_API_SECRET="$FREQTRADE__EXCHANGE__SECRET"
python -m ccxt_ouinex doctor --demo
freqtrade trade --config config.demo.json --strategy OuinexMinimal
```

3. **Live.** Keep `"dry_run": false`, leave `demo_trading` out, use a live key, check it with `python -m ccxt_ouinex doctor`, and start with the smallest sizes and one pair.
   Watch the first trades on the platform itself. Give live a `db_url` of its own.

The key needs `update_open_derivatives_position` when `stoploss_on_exchange` is on (see `account.md`).

### A minimal strategy

Save this file as `user_data/strategies/OuinexMinimal.py`. It is a complete strategy: `freqtrade list-strategies --userdir user_data` lists it.
It trades long only, tests no volume (the platform publishes none), and `leverage()` returns a whole number.

```python
from pandas import DataFrame
from freqtrade.strategy import IStrategy


class OuinexMinimal(IStrategy):
    INTERFACE_VERSION = 3
    timeframe = '15m'
    can_short = False
    minimal_roi = {'0': 0.02}
    stoploss = -0.05
    startup_candle_count = 20

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe['sma'] = dataframe['close'].rolling(20).mean()
        return dataframe

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe.loc[dataframe['close'] > dataframe['sma'], 'enter_long'] = 1
        return dataframe

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe.loc[dataframe['close'] < dataframe['sma'], 'exit_long'] = 1
        return dataframe

    def leverage(self, pair: str, current_time, current_rate: float, proposed_leverage: float, max_leverage: float,
                 entry_tag, side: str, **kwargs) -> float:
        return 2
```

### Backtests

```bash
freqtrade download-data --config config.json --trading-mode futures -t 1h 15m --days 30
freqtrade backtesting --config config.json --strategy OuinexMinimal --timeframe 15m
```

`download-data` writes the `futures` candles. Funding-rate candles are written empty, and `futures_funding_rate` applies. Mark candles are the normal
candles, and the platform has no index price: asking for `mark`, `index` or `funding_rate` candle types explicitly fails with a message that
the exchange does not support them. Candle volume is empty, so do not filter on it. Some instruments have candles from before the platform
launched; they are reference prices, not trading.

## The stop on the exchange

With `order_types["stoploss_on_exchange"]` true, the adapter sets the position's own stop-loss on the platform (see "Stop of an open position" in `orders.md`).
It is not a separate order. Your strategy chooses with its own `order_types`; Freqtrade's default for that key is `false`.
The stop closes at market. A `stoploss: limit` setting is not followed.

Consequences:

- **One stop per position, and it covers the whole position.** The platform nets everything a wallet does on an instrument into one position.
  With the platform stop on, the bot refuses to open a trade on a pair its wallet already holds (a position opened by hand, by another bot, or left over).
  Whatever `stoploss_on_exchange` says, it also refuses a new entry opposite to a position the wallet holds on that pair, because the entry would net
  into it. The refusal is an `InvalidOrderException` and nothing is sent. Use one wallet per bot.
- **A position changed outside the bot** keeps its stop where it is. The bot logs one warning and no longer moves that stop.
- **Trailing and moves** replace the level in place, so the position is never without a stop. A stop trailed tighter than
  `stoploss_on_exchange_interval` can be crossed between two pushes, which then costs an exit at market.
- **A stop already through the market** is refused (`InvalidOrder`) and Freqtrade exits at market.
- **Exits clear the stop first.** In live mode, before every exit the adapter reads the position and clears its stop-loss and take-profit, whatever
  `stoploss_on_exchange` says. If the clear fails, the exit is not sent. If the exit is then refused without ambiguity, the levels are set again.
  After an ambiguous failure (a network cut, a timeout) nothing is set again at once, and Freqtrade sets its stop on its next loop. Use market exits.
- **Gaps.** A market entry carries a provisional stop-loss at Freqtrade's initial level, so a new position is never without one. A limit entry has no
  stop until Freqtrade sets its first one, about one loop (`process_throttle_secs`) plus a few seconds later. After a partial market exit the stop is set
  again at once; after a partial limit exit it is set on the next loop. A level inside the spread is refused locally and the entry goes without that stop.
- **A resting limit exit leaves the position without a stop.** The adapter refuses to set a stop under the bot's own resting limit exit. A limit
  exit is not reduce-only on the platform: if the stop fired first, the exit could later fill on a flat position and open a reversed one.
- **Stop ids** look like `<position id>:sl@<price>~<size>#<n>`. Freqtrade's cancel of such a stop only reads its state (`open`, `canceled`, or `closed` with
  the fill).
- **If the bot stops, nothing closes your positions.** They stay on the platform with their stop. Run the bot under a supervisor and monitor it.
- **`/delete`** removes a trade from the bot only. Close the position on the platform.

Minimum distance: a stop-loss, take-profit or limit price closer than the instrument's minimum distance is refused by the platform.
Keep `stoploss` and any trailing wider than that distance, with some room. A refused stop makes Freqtrade exit at market,
and a refused provisional stop makes the platform refuse the whole entry. See `orders.md`.

## Leverage

Leverage is a whole number on every Ouinex order. The adapter sends the integer part of what the strategy's `leverage()` returns, with a floor of 1
(2.5 is sent as 2, so the position uses more margin than Freqtrade counts). Return whole numbers. The maximum comes from the instrument:
`get_max_leverage` returns `limits.leverage.max` of the market, and there are no leverage tiers. A value outside the instrument's range is refused.
There is no account-level leverage setting, and no liquidation price from the platform: Freqtrade never exits on liquidation live.

## Keys and Docker

Pass the key in the environment, not the file: `FREQTRADE__EXCHANGE__KEY` and `FREQTRADE__EXCHANGE__SECRET`. Read them with `read -rs` (silent input, nothing in the shell history), export them, and pass them to
Docker with `-e NAME` so they never appear in a command line or a committed file. `python -m ccxt_ouinex doctor` reads `OUINEX_API_KEY` and
`OUINEX_API_SECRET`.

A `Dockerfile` on top of the official image:

```dockerfile
FROM freqtradeorg/freqtrade:2026.9
# the image keeps its own Python and CCXT; the connector accepts that CCXT version
RUN pip install --no-cache-dir "ccxt-ouinex[freqtrade]==0.9.4"
ENTRYPOINT ["freqtrade"]
CMD ["--help"]
```

```bash
docker build -t freqtrade-ouinex .
docker run --rm -v "$PWD/user_data:/freqtrade/user_data" -e FREQTRADE__EXCHANGE__KEY -e FREQTRADE__EXCHANGE__SECRET \
    freqtrade-ouinex trade --config /freqtrade/user_data/config.json --strategy OuinexMinimal
```

The adapter's offline tests also pass inside the official Freqtrade 2026.9 image, which carries CCXT 4.5.84. The entry point is plain `freqtrade`. Put the
config and `strategies/` in `user_data/`, which also holds the database, logs and candles; back it up. Add `--restart unless-stopped` for a long-running
bot.

## What the adapter refuses, and why

| You do | Result | Why |
|---|---|---|
| `trading_mode` other than `futures`, or `margin_mode` other than `cross` | Refused | The platform's margin is cross, per wallet, and the adapter is futures only. |
| `walletId: "all"` | Refused at start-up | `all` is for reads. Name one wallet. |
| A live start with a wallet name the key cannot resolve | Stops at start-up | The platform understands wallet ids only. |
| A new entry on a pair the wallet holds, with the platform stop on | `InvalidOrderException`, nothing sent | The stop covers the whole position, so it would cover a position the bot does not own. |
| A new entry opposite to the position the wallet holds | `InvalidOrderException`, nothing sent | It would net into the position, and the trade's own exit would be refused. |
| A stop under the bot's own resting limit exit | Refused, retried on the next loop | The exit is not reduce-only. |
| `mark`, `index` or `funding_rate` candles | "does not support fetching" | The platform has no mark price, index price or funding history. |

## Pitfalls

- Do not run `pip install -U freqtrade ccxt`. Upgrade with a new release of `ccxt-ouinex`.
- One wallet per bot when the bot is not alone on its pairs. Write to each wallet from one process only. The wallet rules are in `account.md`.
- Give each bot its own `bot_name`, `db_url` and, if you use it, `api_server` port.
- Keep `process_throttle_secs` at 15 or more and the pair list short. The connector paces requests at 4 a second by default, and the platform also
  protects itself against bursts. If several bots share one key, budget as if they shared the pace.
- The platform publishes no volume, so a strategy that tests `volume > 0` never trades.
- Freqtrade calls `custom_exit` only when `use_exit_signal` is `True`.
- In dry-run, funding is not simulated. In backtests, funding is ignored.
