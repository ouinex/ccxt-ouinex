# -*- coding: utf-8 -*-
"""Freqtrade adapter for the Ouinex perpetuals. Connector for the Ouinex exchange, published by Ouinex. Not part of the CCXT project.

    freqtrade trade --config config.json               # the plain command works: ccxt_ouinex_autoload.pth calls register()
    freqtrade-ouinex trade --config config.json        # fallback console script: register(), then Freqtrade's own CLI

or, from your own Python:

    from ccxt_ouinex.freqtrade_ouinex import register
    register()                                          # BEFORE Freqtrade builds its exchange

Why this file exists. Freqtrade only accepts exchanges that (1) are listed in `ccxt.exchanges`, (2) resolve as `ccxt.<name>` (sync) and `ccxt.async_support.<name>` (candle
downloads), and (3) have a class `freqtrade.exchange.<Name>` for futures. `register()` wires the three.

Stop-loss on the exchange. The stop is the stop_loss CARRIED BY THE POSITION (`update_open_margin_position`, sent by the connector for `stopLossPrice` on the closing side of an
open position): the platform cancels it with the position. A STANDALONE stop order is never used: it is not cancelled when its position closes and, with no position, it opens
one when it triggers. `create_stoploss` sets the position's stop_loss IN PLACE (a synthetic order, id `<position id>:sl@<price>~<size>#<ms>`: the level, the size of the position
it was set for, in contracts, and the placement time in ms, which is also the order's timestamp); `fetch_stoploss_order` reads the position (`closed` with the closing fill, fee
included, once the stop closed the position). THE STOP STATE IS THE PLATFORM'S, NOTHING IS KEPT IN MEMORY: a restart changes nothing. The adapter only remembers its own recent
exits per pair (about a minute, current trade only) to tell a lagging position row from a changed one; this decides no stop state.

Invariants:
  1. One stop per position, one wallet per bot. The platform keeps one position per instrument and wallet and nets everything the wallet does into it: several strategies need
     one sub-wallet each. A NEW trade on a pair the wallet already holds is refused (nothing sent) when `stoploss_on_exchange` is on; so is an entry opposite to the held position.
  2. `cancel_stoploss_order` of a pinned position stop is READ-ONLY, it never clears: it answers the stop's real state (`open` / `canceled` / `closed`). Trailing sets the new
     level over the old one in place, so the position's stop is never empty.
  3. Exits are market orders. An order that closes or reduces the position first clears the closing legs it carries (stop-loss AND take-profit), synchronously: a resting exit is
     not reduce-only on the platform, so a stop that fired first could let it fill later on a flat wallet and open a reversed position. If the clear fails the exit is NOT sent.
     If the exit is then refused without ambiguity, the cleared levels are set again; after a partial market exit they are set again on what is left. After an AMBIGUOUS failure
     (network cut, timeout) nothing is set again until Freqtrade's next stop check.
  4. A size change (DCA, partial exit, a position changed outside the bot) makes the poll answer `canceled` only when the change is the trade's own, so Freqtrade sets its stop
     again for the new size. A change made outside the bot is warned of once, and the stop stays at its level. A position row that lags a change is a TemporaryError, never an
     exit at market of a healthy position.
  5. The MARKET entry of a new trade carries a provisional stop-loss attached (params.stopLoss) at the level Freqtrade computes for its initial stop; Freqtrade's first
     `create_stoploss` sets its exact level over it in place. A leg the connector refuses before sending is dropped with a WARNING and the entry goes out without it.
Gaps: a LIMIT entry carries no provisional stop, so its position has no stop for about one Freqtrade loop (`internals.process_throttle_secs`). A LIMIT exit that rests leaves the
position without a stop until it fills or is cancelled: the adapter refuses a stop under it (TemporaryError). Set `unfilledtimeout.exit` when exits can be LIMIT orders.
Freqtrade's `/delete` removes the trade from the bot only: the position and its stop stay on the platform.

Options. `stoploss_on_exchange` is ON in `_ft_has`; each strategy still turns it on or off with its own `order_types["stoploss_on_exchange"]` (Freqtrade's default for that key is
False). The stop is market only: `stoploss: limit` is not refused at start-up, the stop falls back to market, and it covers the whole position. A stop priced on the wrong side of
the market is refused by the connector (`InvalidOrder`: Freqtrade then exits at market). `options.legacyAttachedStopLossPrice` never applies to a reduceOnly order.
`stoploss_blocks_assets` stays True: Freqtrade then cancels (a read) BEFORE it places an exit and books a stop that had already fired; the adapter's own clear removes the stop.

Wallet. One bot = one Ouinex wallet. Set it in the Freqtrade config, it reaches the connector (sync and async):

    "exchange": {"name": "ouinex", ..., "ccxt_config": {"options": {"walletId": "<wallet id or name>"}}}

Without it everything goes to MAIN, the main wallet. The bot treats the positions on its pairs as its own: do not trade those pairs by hand in the same wallet. Margin and
liquidation are shared by the whole wallet.

Products quoted in another currency (GER40 in EUR, JP225 in JPY) are booked by the platform in the settlement currency (`USD`): Freqtrade is given a patched VIEW of those markets
(`linear` True, `contractSize` = the quote->settlement rate from `fetch_quote_to_settle_rate`; the connector's own market dicts are never touched), so its stake and fees are
in the settlement currency and the price stays in the quote currency.
"""

import copy
import json
import logging
import os
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import ccxt
from ccxt.base.errors import BadRequest
from freqtrade.constants import BuySell
from freqtrade.enums import MarginMode, RunMode, TradingMode
from freqtrade.exceptions import DDosProtection, InvalidOrderException, OperationalException, TemporaryError
from freqtrade.exchange import ROUND_DOWN, ROUND_UP, Exchange, price_to_precision
from freqtrade.exchange.exchange_types import FtHas

from ccxt_ouinex import register as register_ccxt
from ccxt_ouinex.advanced_base import SYNTHETIC_STOP_ID
from ccxt_ouinex.private_base import WALLET_ID_PATTERN

logger = logging.getLogger(__name__)

# Parameter of the ESTIMATE of the liquidation price that the adapter gives to Freqtrade (CROSS, per WALLET: capital = balance + floating P&L of ALL the
# positions of the wallet; the estimate puts the liquidation where capital falls to LIQUIDATION_RATIO x the used margin). It is not a level guaranteed by the platform.
LIQUIDATION_RATIO = 0.95

SETTLE_RATE_KEY = "ouinexQuoteToSettle"   # in the `info` of the patched view of a market: the rate Freqtrade's contractSize carries
STOP_KEPT_KEY = "ouinexStopKept"          # in the `info` of a polled stop answered `open` although the position's size changed: why it is kept (see fetch_stoploss_order)

# A stop set right after a size change (partial exit, DCA fill) can meet a position row that has not caught up yet (for example right after a partial
# reduction): the connector then refuses the size. The stop is tried again, STOP_SIZE_RETRY_DELAY seconds apart, at most STOP_SIZE_RETRIES times and within
# STOP_SIZE_RETRY_BUDGET seconds in total, and ONLY within STOP_SIZE_RETRY_WINDOW seconds of a size change the bot knows of (the latest fill booked on the trade, or
# the adapter's latest exit on the pair): a size that differs outside that window is not a lag, it will not come, and waiting for it would slow Freqtrade's loop (one
# loop for every pair) on every stop check. After that the refusal is raised at once (see create_stoploss for which one).
STOP_SIZE_RETRY_DELAY = 1.0
STOP_SIZE_RETRIES = 4
STOP_SIZE_RETRY_BUDGET = 4.0
STOP_SIZE_RETRY_WINDOW = 15.0
# Once a size refusal is raised, a position row that still shows the size the trade had BEFORE the bot's own latest change (the trade's amount before its latest booked fill, or
# the size the adapter read before its own latest exit), or that shows no position at all right after the trade's entry filled, is a row that has not caught up yet (it catches up within seconds): with no stop on the position that is TemporaryError (Freqtrade tries again on its next loop, no wait beyond the retry above), never the exit at market of a
# healthy position, for up to STOP_SIZE_LAG_GRACE seconds after that change. Past it the row is taken as final and the usual rule applies (an exit at market).
STOP_SIZE_LAG_GRACE = 60.0
# A stop the bot can no longer move (the position changed outside the bot, see fetch_stoploss_order) while Freqtrade wants it moved: a WARNING naming both levels, again at most
# once every OUTSIDE_HOLD_WARNING_EVERY seconds per pair while it lasts (besides the one warning per pair and size that says the position changed)
OUTSIDE_HOLD_WARNING_EVERY = 600.0
# The `#<ms>` of a pinned stop id is the placement time (_next_stop_nonce); one read as a plausible epoch in milliseconds (from 2020-01-01 to a day ahead) is the stop order's
# timestamp (see _stamp_placement)
PLACEMENT_MS_FLOOR = 1577836800000
# A PARTIAL market exit (less than the position read at the clear) sets the levels it cleared again at once, on what is left, once the exit is FINAL on the platform (it can no
# longer fill: a final order cannot fill after a stop fire and reverse the wallet). The create answer never says so (the connector reports a new order `open`, filled 0), so
# the order is read, EXIT_FINAL_READS times at most, about EXIT_FINAL_DELAY seconds apart (a read takes a fraction of a second at the connector's default pace; slower paces stretch it).
EXIT_FINAL_READS = 3
EXIT_FINAL_DELAY = 1.0
_sleep = time.sleep   # the wait between two tries (the offline tests replace it)
_monotonic = time.monotonic   # the clock of the adapter's own size changes (the offline tests move it)
_entry_leg = threading.local()   # .level: the provisional stop-loss of the entry being sent by THIS thread (create_order), read by _get_params within the same call


class Ouinex(Exchange):
    """Ouinex perpetuals. Margin mode: CROSS (each wallet is its own margin pool)."""

    _ft_has: FtHas = {
        # ON by default. Freqtrade then accepts a strategy that asks for the platform stop;
        # each strategy still chooses with its own order_types["stoploss_on_exchange"] (Freqtrade's default for that key is False)
        "stoploss_on_exchange": True,
        "supports_demo_trading": True,        # `exchange.demo_trading: true` -> Freqtrade calls api.enable_demo_trading(True): the demo hosts, and no fee there (options.sandboxFees)
        "stoploss_order_types": {"market": "market"},   # the position's stop closes at market: a `stoploss: limit` config is NOT refused, it falls back to market
        # Freqtrade's own default names: the connector reads `stopLossPrice` + `reduceOnly` on the closing side of an open position as the position's stop_loss
        "stop_price_param": "stopLossPrice",
        "stop_price_prop": "stopLossPrice",
        "stoploss_query_requires_stop_flag": False,   # the synthetic order id (<position id>:sl@<price>) is recognised by the connector: no flag needed
        "stoploss_blocks_assets": True,       # see the module docstring: the platform cancels the position's stop with the position, but a resting limit exit could open a reversed position if the stop fired first
        "ohlcv_candle_limit": 10000,          # a date_range query honours a large limit; 10000 stays well under the timeout
        "ohlcv_has_history": True,            # date_range goes back in time
        "ohlcv_partial_candle": True,         # the venue returns the bar being built
        "tickers_have_quoteVolume": False,    # no volume is public
        "tickers_have_percentage": False,
        "tickers_have_bid_ask": True,
        "tickers_have_price": True,           # `last` is None: Freqtrade then prices on bid/ask only
        "trades_has_history": False,
        "ws_enabled": False,                  # no ccxt.pro class: the websocket of Freqtrade stays off
    }
    _ft_has_futures: FtHas = {
        "ccxt_futures_name": "swap",
        # no mark price is public: mark candles are the plain candles
        "mark_ohlcv_price": "futures",
        "mark_ohlcv_timeframe": "1h",
        "funding_fee_timeframe": "1h",
        "funding_fee_candle_limit": 1000,
        "uses_leverage_tiers": False,         # the only public data is min/max leverage per instrument
        "floor_leverage": True,               # leverage is an integer on the venue's instruments
        # the connector's order `cost` is contracts x price (quote currency): like `amount`, it is converted with the patched
        # contractSize (x rate) to the settlement currency. Without `cost` here, a GER40 order would be costed in EUR.
        "order_props_in_contracts": ["amount", "cost", "filled", "remaining"],
    }

    _supported_trading_mode_margin_pairs: list[tuple[TradingMode, MarginMode]] = [
        (TradingMode.FUTURES, MarginMode.CROSS),
    ]

    _funding_warned = False
    _ft_view: dict | None = None        # Freqtrade's patched view of the markets (see reload_markets)
    _rate_pins: dict | None = None      # pair -> rate kept while a trade is open on it (see _pin_rate)
    _excluded_warned: set | None = None
    _outside_warned: set | None = None  # (pair, platform size) already warned of as changed outside the bot (see fetch_stoploss_order)
    _outside_held: dict | None = None   # pair -> _monotonic() of the latest warning that a stop move Freqtrade wanted is held back (see stoploss_adjust)
    _size_events: dict | None = None    # pair -> list, oldest first, of (_monotonic() of one of the adapter's own exits on it, the position size read before it in contracts or None, the exit's amount in contracts (the order's, on the amount grid) or None, the id of the order the exit returned or None when it failed ambiguously, its ordertype), kept STOP_SIZE_LAG_GRACE seconds, for the current trade only (an entry of a new trade drops them), an exit refused without ambiguity left out: tells a lagging row of the platform, the reason of a resized stop ('own_exit'), a lag of Freqtrade's books (an own exit it has an order for and has not booked yet) and a limit exit of the bot that may still rest, never a stop state

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._log_wallet()

    # ------------------------------------------------------------------ products quoted in another currency

    @staticmethod
    def _needs_settle_view(market: dict) -> bool:
        """a Ouinex swap quoted in a currency other than its settlement (USD and USDT are one unit)"""
        if market.get("type") != "swap" or not market.get("settle") or market.get("linear") is True:
            return False
        unit = lambda code: "USD" if code == "USDT" else code  # noqa: E731
        return unit(market.get("quote")) != unit(market["settle"])

    def reload_markets(self, force: bool = False, *, load_leverage_tiers: bool = True) -> None:
        """Freqtrade's own reload, then the patched view: re-applied after EVERY reload (Freqtrade reassigns `_markets` to
        the connector's raw markets each time), so the rates are refreshed every `markets_refresh_interval`."""
        super().reload_markets(force, load_leverage_tiers=load_leverage_tiers)
        if self._markets and self._markets is not self._ft_view:
            self._markets = self._ft_view = self._settle_view(self._markets)

    def _settle_view(self, raw: dict) -> dict:
        """copy of the markets where every swap quoted in another currency is `linear` with `contractSize` = rate. A market
        whose rate cannot be obtained is left OUT with one warning (never a guessed rate)."""
        if self._excluded_warned is None:
            self._excluded_warned = set()
        pins = self._load_pins()
        rates: dict = {}      # quote currency -> rate (or None when it could not be read)
        wanted = [symbol for symbol, market in raw.items() if self._needs_settle_view(market) and symbol not in pins]
        try:  # ONE price request for every market (the connector paces every request)
            batch = self._api.fetch_quote_to_settle_rates(wanted) if wanted else {}
        except Exception:  # noqa: BLE001  the single calls below say why
            batch = {}
        for symbol, value in batch.items():
            rates[raw[symbol]["quote"]] = float(value)
        view: dict = {}
        shown: dict = {}
        for symbol, market in raw.items():
            if not self._needs_settle_view(market):
                view[symbol] = market
                continue
            rate = pins.get(symbol)
            if rate is None:
                key = market["quote"]
                if key not in rates:
                    try:
                        rates[key] = float(self._api.fetch_quote_to_settle_rate(symbol))
                    except Exception as e:  # noqa: BLE001  NotSupported, ExchangeNotAvailable, network: the market is left out
                        rates[key] = None
                        reason = f"{type(e).__name__}: {e}"
                        for other, m in raw.items():
                            if m.get("quote") == key and self._needs_settle_view(m) and other not in self._excluded_warned:
                                self._excluded_warned.add(other)
                                logger.warning("Ouinex: %s is NOT tradable in Freqtrade, no %s to %s rate (%s)", other, key,
                                               market["settle"], reason)
                rate = rates[key]
            if not rate or rate <= 0:
                continue
            self._excluded_warned.discard(symbol)
            patched = copy.deepcopy(market)
            patched["linear"] = True
            patched["inverse"] = False
            patched["contractSize"] = rate
            patched["info"] = dict(patched.get("info") or {}, **{SETTLE_RATE_KEY: rate})
            view[symbol] = patched
            shown[market["quote"]] = rate
        if shown:
            logger.info("Ouinex products quoted in another currency: %d markets tradable, quote->settle rates %s",
                        sum(1 for m in view.values() if SETTLE_RATE_KEY in (m.get("info") or {})),
                        ", ".join(f"{q}={r:.6g}" for q, r in sorted(shown.items())))
        return view

    def get_pair_quote_currency(self, pair: str) -> str:
        """The currency Freqtrade values a pair in: the SETTLEMENT currency of a swap (GER40/EUR:USD -> USD), so the pairlist
        accepts it against the stake currency."""
        market = self.markets.get(pair, {})
        if market.get("type") == "swap" and market.get("settle"):
            return market["settle"]
        return super().get_pair_quote_currency(pair)

    def get_markets(self, base_currencies=None, quote_currencies=None, *args, **kwargs) -> dict[str, Any]:
        """same as Freqtrade's, with `quote_currencies` compared to the effective quote (the settlement of a swap)"""
        markets = super().get_markets(base_currencies, None, *args, **kwargs)
        if quote_currencies:
            markets = {k: v for k, v in markets.items() if self.get_pair_quote_currency(k) in quote_currencies}
        return markets

    # The rate is part of the CONTRACT of an open trade: Freqtrade stores coins (= contracts x rate) and converts back at the exit,
    # so a rate that moved in between would close a slightly different quantity than the position holds (dust left open).
    # While a trade is open on a pair its rate is therefore pinned (kept across market reloads and restarts, in a small file of
    # the user_data directory) and only refreshed once the pair is flat.

    def _trading_run(self) -> bool:
        return self._config.get("runmode") in (RunMode.DRY_RUN, RunMode.LIVE)

    def _pins_path(self) -> Path | None:
        directory = self._config.get("user_data_dir")
        if not directory or not self._trading_run():
            return None
        return Path(directory) / ("ouinex_quote_rates_dry_run.json" if self._config.get("dry_run") else "ouinex_quote_rates_live.json")

    def _load_pins(self) -> dict:
        if not self._trading_run():
            return {}
        if self._rate_pins is None:
            pins = {}
            path = self._pins_path()
            if path is not None and path.exists():
                try:
                    pins = {k: float(v) for k, v in json.loads(path.read_text()).items() if float(v) > 0}
                except (OSError, ValueError, AttributeError):
                    logger.warning("Ouinex: %s is unreadable, no quote->settle rate is pinned", path)
            self._rate_pins = pins
        open_pairs = self._open_trade_pairs()
        if open_pairs is not None:  # the trades database is up: a pair with no open trade no longer needs its pin
            released = [pair for pair in self._rate_pins if pair not in open_pairs]
            for pair in released:
                del self._rate_pins[pair]
            if released:
                self._save_pins()
        return dict(self._rate_pins)

    @staticmethod
    def _open_trade_pairs() -> set | None:
        """pairs with an open trade, None when the trades database is not available yet (the exchange is built BEFORE it)"""
        try:
            from freqtrade.persistence import Trade
            return {t.pair for t in Trade.get_trades_proxy(is_open=True)}
        except Exception:  # noqa: BLE001
            return None

    def _save_pins(self) -> None:
        path = self._pins_path()
        if path is None:
            return
        tmp = path.with_name(path.name + ".tmp")
        try:  # a temporary file then a rename: a crash mid-write leaves the previous pins, never a torn file (a lost pin moves contractSize under an open trade)
            tmp.write_text(json.dumps(self._rate_pins or {}, indent=1, sort_keys=True))
            os.replace(tmp, path)
        except OSError as e:
            logger.warning("Ouinex: cannot write %s (%s): rates stay pinned in memory only", path, e)
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    def _pin_rate(self, pair: str) -> None:
        market = self.markets.get(pair, {})
        rate = (market.get("info") or {}).get(SETTLE_RATE_KEY)
        if rate is None or not self._trading_run():
            return
        self._load_pins()
        if pair not in self._rate_pins:
            self._rate_pins[pair] = rate
            self._save_pins()

    def create_order(self, *, pair: str, ordertype: str, side: BuySell, amount: float, rate: float, leverage: float,
                     time_in_force: str = "GTC", reduceOnly: bool = False, initial_order: bool = True):
        cleared, held = None, None
        if reduceOnly:
            # the position's stop-loss / take-profit go FIRST (synchronously, whatever stoploss_on_exchange says: a stop set by an earlier run or by hand in the
            # app fires the same way): a failed clear means no exit is sent. Live: one position read per exit, plus the clear when a leg is set
            cleared, held = self._clear_stop_before_exit(pair)
        else:
            level = None
            if initial_order:  # the entry of a NEW trade (Freqtrade passes initial_order=False for a DCA entry on its open trade)
                self._refuse_entry_on_a_held_instrument(pair, side)
                if self._size_events is not None and not self._config["dry_run"]:
                    self._size_events.pop(pair, None)  # the exits of the previous trade on the pair (within 60 s) are not this trade's
                level = self._provisional_stop(pair, ordertype, side, rate, leverage)
            self._pin_rate(pair)  # the entry is converted to contracts with the CURRENT rate: keep it until the pair is flat
            if level is not None:
                return self._entry_with_provisional_stop(pair, level, dict(pair=pair, ordertype=ordertype, side=side, amount=amount, rate=rate, leverage=leverage,
                                                                             time_in_force=time_in_force, reduceOnly=reduceOnly, initial_order=initial_order))
        refused = False
        order = None
        try:
            order = super().create_order(pair=pair, ordertype=ordertype, side=side, amount=amount, rate=rate, leverage=leverage,
                                         time_in_force=time_in_force, reduceOnly=reduceOnly, initial_order=initial_order)
        except (InvalidOrderException, TemporaryError) as e:  # DDosProtection is a TemporaryError
            refused = self._refused_without_ambiguity(e)
            if cleared is not None and refused:
                self._restore_stop(pair, cleared)
            raise
        # Any other failure is AMBIGUOUS (the exit may have gone through): nothing is set again NOW, a stop set back under a resting exit is the reversal the clear exists to
        # prevent. That lasts until Freqtrade's next stop check only: it knows no exit order, its poll reads its stop `canceled` (cleared), and it sets its stop again if the trade
        # is still open, under a resting LIMIT exit that did go through if there is one (a market exit cannot rest: it filled, or it was not placed).
        finally:
            if reduceOnly and not self._config["dry_run"] and not refused:  # an exit refused without ambiguity changed nothing: no event (it would hide a real outside change)
                # the position's size may change now (and its row can lag it): a stop set soon after may be read again. The amount is the RETURNED order's (Freqtrade truncated it
                # to the amount grid: its amount is in coins, contracts x the contract size), the id is None after an ambiguous failure (Freqtrade has no order, it never books that exit)
                exited = self._amount_to_contracts(pair, order["amount"]) if isinstance(order, dict) and order.get("amount") is not None else self._amount_to_contracts(pair, amount)
                self._note_size_change(pair, held, self._api.position_size(pair, exited), order.get("id") if isinstance(order, dict) else None, ordertype)
        if cleared is not None:
            self._rearm_after_partial_exit(pair, ordertype, amount, held, order, cleared)
        return order

    def _refuse_entry_on_a_held_instrument(self, pair: str, side: BuySell = "buy") -> None:
        """The entry of a NEW trade (Freqtrade has no open trade on the pair) in a wallet that already holds a position on that pair is REFUSED, nothing sent, in live mode when the
        strategy's effective order_types["stoploss_on_exchange"] is true (Freqtrade's merged config, the strategy's order_types included; not the adapter's _ft_has flag). The
        platform keeps ONE position per instrument and wallet and nets into it whatever the wallet holds (a position opened by hand, another bot, dust left by an earlier trade), and
        its stop covers that WHOLE position: the bot could not set a stop for its own trade alone (every placement refused for its size), and Freqtrade, its own stop check switched
        off by stoploss_on_exchange, would leave the trade with no stop anywhere. One position read per new entry (a fraction of a second at the default pace); a DCA entry on the open
        trade is not checked. A failed read sends nothing either (TemporaryError, Freqtrade tries again on its next signal).
        Whatever stoploss_on_exchange says, a new entry OPPOSITE to the position the wallet holds on the pair (a buy on a short, a sell on a long) is refused too: it would net into
        that position and reduce it, and the trade's own exit would then be refused (reduceOnly would add), leaving the trade stuck. A same-side entry is sent as before."""
        if self._config["dry_run"]:
            return
        stop_on = bool((self._config.get("order_types") or {}).get("stoploss_on_exchange"))
        try:
            rows = [p for p in self._api.fetch_positions([pair]) if p.get("symbol") == pair]
        except ccxt.DDoSProtection as e:
            raise DDosProtection(e) from e
        except ccxt.BaseError as e:
            raise TemporaryError(f"Ouinex: the positions of {pair} could not be read before the entry ({e.__class__.__name__}: {e}): the entry is NOT sent") from e
        if rows and not stop_on:
            opposite = "short" if side == "buy" else "long"
            rows = [p for p in rows if p.get("side") == opposite]
            if rows:
                held = ", ".join(f"{p.get('side')} {p.get('contracts')}" for p in rows)
                raise InvalidOrderException(
                    f"Ouinex: the wallet already holds a {opposite} position on {pair} ({held}) and Freqtrade has no open trade on it: this {side} entry is NOT sent. The platform keeps "
                    f"one position per instrument and wallet and nets everything the wallet does into it: the entry would reduce that position, and the trade's own exit would then be "
                    f"refused (reduceOnly would add). Several strategies need one sub-wallet each (see the wallets section of the account guide: python -m ccxt_ouinex docs account), or close that position")
            return
        if rows:
            held = ", ".join(f"{p.get('side')} {p.get('contracts')}" for p in rows)
            raise InvalidOrderException(
                f"Ouinex: the wallet already holds a position on {pair} ({held}) and Freqtrade has no open trade on it: the entry is NOT sent. With stoploss_on_exchange the bot's stop "
                f"is set on the platform, where a stop covers the WHOLE position of the instrument (the platform nets everything a wallet holds on it into one position): it would "
                f"cover a position the bot does not own, and could not be set for the bot's trade alone. Several strategies need one sub-wallet each (see the wallets section of the account guide: python -m ccxt_ouinex docs account), or close that position")

    def _provisional_stop(self, pair: str, ordertype: str, side: BuySell, rate: float, leverage: float) -> float | None:
        """The stop-loss level attached to the entry of a NEW trade (see _entry_with_provisional_stop), or None when there is none: live mode only, a MARKET entry only (a resting
        limit entry carries no leg), and only when the strategy's effective order_types["stoploss_on_exchange"] is true
        (Freqtrade's merged config, the one the entry guard reads). The level is the one Freqtrade computes for its initial stop, with ITS formula and rounding
        (Trade.adjust_stop_loss: rate x (1 - |stoploss| / leverage) for a long, x (1 + ...) for a short; price_to_precision rounded UP for a long, DOWN for a short), on the rate of
        the entry instead of the fill price Freqtrade will use: its first stop, one loop later, sets its exact level over this one IN PLACE."""
        if self._config["dry_run"] or ordertype != "market" or not (self._config.get("order_types") or {}).get("stoploss_on_exchange"):
            return None
        try:
            stoploss, rate = float(self._config.get("stoploss")), float(rate)
        except (TypeError, ValueError):
            return None
        if not stoploss or not rate or rate <= 0:
            return None
        is_short = side == "sell"
        leverage = leverage or 1.0
        new_loss = float(rate * (1 + abs(stoploss / leverage))) if is_short else float(rate * (1 - abs(stoploss / leverage)))
        level = price_to_precision(new_loss, self.get_precision_price(pair), self.precision_mode_price, rounding_mode=ROUND_DOWN if is_short else ROUND_UP)
        return level if level and level > 0 else None

    def _entry_with_provisional_stop(self, pair: str, level: float, order: dict):
        """Freqtrade's own create_order of the entry, with a stop-loss leg ATTACHED (params.stopLoss = {'triggerPrice': level}, added by _get_params for this one call): the platform
        sets it on the new position with the fill (as its own app does), so the position is never without a stop while Freqtrade's first stop is one loop away (about one loop).
        Freqtrade's first create_stoploss then sets its exact level over it, in place, under the usual pinned id. Never blocks the entry: when the CONNECTOR refuses the leg before
        sending anything (a level through the platform's book, the book unreadable: `attached_leg_check` on its error), the entry is sent again WITHOUT it, with a WARNING (the old
        behaviour). Any other failure is the entry's own and is raised as it is: never a second entry after a failure that may have sent the first one."""
        _entry_leg.level = level
        try:
            result = super().create_order(**order)
        except (InvalidOrderException, TemporaryError) as e:
            if not getattr(e.__cause__, "attached_leg_check", False):
                raise
            logger.warning("Ouinex: the provisional stop-loss %s of the %s entry was refused before anything was sent (%s: %s): the entry is sent WITHOUT it, and the position has no "
                           "stop until Freqtrade sets its own one loop after the fill", level, pair, type(e.__cause__).__name__, e.__cause__)
            _entry_leg.level = None
            return super().create_order(**order)
        finally:
            _entry_leg.level = None
        logger.info("Ouinex: %s entry sent with a provisional stop-loss %s attached to the position (Freqtrade sets its own level over it, in place, on its next loop)", pair, level)
        return result

    def _note_size_change(self, pair: str, before: float | None = None, exited: float | None = None, order_id: str | None = None, ordertype: str | None = None) -> None:
        """the adapter's own exit on the pair (its clear included), with the position's size it read before it, the amount it exits (contracts on the amount grid, None when not read),
        the id of the order it returned (None after an ambiguous failure: Freqtrade has no order to book) and its ordertype; the exits of the last STOP_SIZE_LAG_GRACE seconds are kept,
        oldest first (several REST exits can come before Freqtrade's main loop books the first)"""
        if self._size_events is None:
            self._size_events = {}
        now = _monotonic()
        kept = [event for event in self._size_events.get(pair, []) if now - event[0] <= STOP_SIZE_LAG_GRACE]
        kept.append((now, before, exited, order_id, ordertype))
        self._size_events[pair] = kept

    def _latest_size_event(self, pair: str) -> tuple | None:
        """the adapter's latest own exit on the pair (time, size before, amount, order id or None, ordertype), None when it made none"""
        events = (self._size_events or {}).get(pair)
        return events[-1] if events else None

    def _own_exit_not_booked(self, pair: str, trade_contracts: float | None, platform_contracts: float | None) -> bool:
        """True when a recent own exit of the adapter (at most STOP_SIZE_LAG_GRACE s old) is not booked yet on the copy of the trade the caller sees: the trade still holds the size read
        before that exit, the platform shows less, and no less than the exits since then (that one included) can explain (an unknown amount: unbounded, any smaller size is accepted).
        ONLY exits that returned an order count, the "before" match and the sum alike: Freqtrade has an order for them and will book them; an exit that failed ambiguously (and may have
        gone through) leaves Freqtrade with no order: see _listed_ambiguous_exit (left to Freqtrade's recovery when the platform lists it, else the exit at market at the first stop check).
        Sizes on the amount grid (position_size, same_position_size). A platform size of None is False"""
        if platform_contracts is None:
            return False
        platform = self._api.position_size(pair, platform_contracts)
        now = _monotonic()
        recent = [event for event in (self._size_events or {}).get(pair, []) if now - event[0] <= STOP_SIZE_LAG_GRACE and event[3] is not None]
        for i, (_, before, *_) in enumerate(recent):
            if before is None or not self._api.same_position_size(pair, before, trade_contracts):
                continue
            start = self._api.position_size(pair, before)
            if not platform < start:
                continue
            amounts = [event[2] for event in recent[i:]]
            if None in amounts or platform >= self._api.position_size(pair, start - sum(amounts)):
                return True
        return False

    @staticmethod
    def _utc(when: datetime) -> datetime:
        return when if when.tzinfo else when.replace(tzinfo=UTC)   # the trades database gives naive UTC back

    def _fills(self, trade) -> list:
        """(local time, order) of every FILL booked on the trade (an entry, a DCA, a partial exit; never its stop), oldest first. The time is the latest Freqtrade stamped it with: the
        local time it booked the fill (order_update_date) or the fill time it was given (order_filled_date)"""
        fills = []
        for order in trade.orders:
            if order.ft_order_side == "stoploss" or not (order.filled or 0):
                continue
            dates = [self._utc(when) for when in (order.order_update_date, order.order_filled_date) if when is not None]
            if dates:
                fills.append((max(dates), order))
        return sorted(fills, key=lambda item: item[0])

    def _size_changed_recently(self, pair: str) -> bool:
        """a size change the bot knows of within STOP_SIZE_RETRY_WINDOW seconds: the adapter's own latest exit on the pair (its clear included), or the latest FILL booked on
        Freqtrade's open trade of the pair (an entry, a DCA, a partial exit: the local time Freqtrade booked it, order_update_date, or the fill time it was given, order_filled_date)"""
        event = self._latest_size_event(pair)
        if event is not None and _monotonic() - event[0] <= STOP_SIZE_RETRY_WINDOW:
            return True
        trade = self._open_trade(pair)
        if trade is None:
            return False
        now = datetime.now(UTC)
        return any((now - when).total_seconds() <= STOP_SIZE_RETRY_WINDOW for when, _ in self._fills(trade))

    def _own_size_change(self, pair: str) -> tuple | None:
        """the bot's latest OWN change of the pair's size: (the size of the position before it, contracts on the amount grid or None when unknown, its age in seconds); None when the bot
        knows of none. Two sources, the more recent wins: the adapter's latest exit on the pair (the size it read at the clear, kept in memory: lost on a restart) and the latest fill
        booked on Freqtrade's open trade (the trade's amount before it: the amount now minus an entry fill, plus an exit fill; Freqtrade's database, kept across restarts)"""
        found = None
        event = self._latest_size_event(pair)
        if event is not None:
            found = (event[1], max(0.0, _monotonic() - event[0]))
        trade = self._open_trade(pair)
        fills = self._fills(trade) if trade is not None else []
        if fills:
            when, order = fills[-1]
            age = max(0.0, (datetime.now(UTC) - when).total_seconds())
            if found is None or age < found[1]:
                filled = order.safe_filled if order.ft_order_side == trade.entry_side else -order.safe_filled
                found = (self._amount_to_contracts(pair, max(0.0, trade.amount - filled)), age)
        if found is not None and found[0] is not None:
            found = (self._api.position_size(pair, found[0]), found[1])
        return found

    def _entry_fill_age(self, pair: str) -> float | None:
        """seconds since the ENTRY of Freqtrade's open trade of the pair filled (its first entry fill booked), None when there is no such trade or fill"""
        trade = self._open_trade(pair)
        entries = [when for when, order in (self._fills(trade) if trade is not None else []) if order.ft_order_side == trade.entry_side]
        return max(0.0, (datetime.now(UTC) - entries[0]).total_seconds()) if entries else None

    def _listed_ambiguous_exit(self, pair: str, asked: float | None, held: float | None):
        """(event, order id) when a recent AMBIGUOUS own exit of the adapter (order id None, at most STOP_SIZE_LAG_GRACE s old) explains the platform's smaller size (same arithmetic as
        _own_exit_not_booked: the size before equals the trade's, the platform is below it and no less than the exits since can explain, an unknown amount unbounded) AND the platform lists
        its order: ONE narrow read (fetch_orders(pair, now - (STOP_SIZE_LAG_GRACE + 120 s)): the exit looked for is less than the grace period old, and the window is one tile, one request), an order on the trade's exit side with something filled
        that the trade does not know yet. None otherwise (no such exit, no open trade, the read failed): the caller falls through to the exit at market"""
        if held is None:
            return None
        platform = self._api.position_size(pair, held)
        now = _monotonic()
        recent = [event for event in (self._size_events or {}).get(pair, []) if now - event[0] <= STOP_SIZE_LAG_GRACE]
        found = None
        for i, event in enumerate(recent):
            before = event[1]
            if event[3] is not None or before is None or not self._api.same_position_size(pair, before, asked):
                continue
            start = self._api.position_size(pair, before)
            if not platform < start:
                continue
            amounts = [e[2] for e in recent[i:]]
            if None in amounts or platform >= self._api.position_size(pair, start - sum(amounts)):
                found = event
                break
        if found is None:
            return None
        trade = self._open_trade(pair)
        if trade is None:
            return None
        try:
            orders = self.fetch_orders(pair, datetime.now(UTC) - timedelta(seconds=STOP_SIZE_LAG_GRACE + 120))
        except Exception:  # noqa: BLE001
            return None
        known = {o.order_id for o in trade.orders}
        for order in orders or []:
            if order.get("side") == trade.exit_side and (order.get("filled") or 0) > 0 and order.get("id") not in known:
                return found, order.get("id")
        return None

    def _size_refusal(self, pair: str, mismatch: dict, retried: bool):
        """what a stop refused for its size alone becomes once it will not be read again (see create_stoploss)"""
        held, asked, level = mismatch.get("held"), mismatch.get("asked"), mismatch.get("stop_loss")
        sizes = f"the {pair} position on the platform is {held} contracts, the trade's stop is for {asked}" + (" (read again for a few seconds)" if retried else "")
        if level is not None:
            return TemporaryError(f"Ouinex: {sizes}: the stop is NOT moved; the stop the position carries ({level}) stays and covers the whole position. Freqtrade tries again on its next loop")
        if self._own_exit_not_booked(pair, asked, held):
            event = self._latest_size_event(pair)
            return TemporaryError(
                f"Ouinex: {sizes}: the platform shows {held} contracts, the trade still holds {asked}. That is the bot's own exit of {_monotonic() - event[0]:.0f} s ago, not yet booked by "
                f"Freqtrade (the copy of the trade this loop sees was read before it), and the position carries no stop until Freqtrade books the exit and sets its stop for the size left, "
                f"on its next loop. NOT an exit at market")
        listed = self._listed_ambiguous_exit(pair, asked, held)
        if listed is not None:
            return TemporaryError(
                f"Ouinex: {sizes}: the platform shows {held} contracts, the trade still holds {asked}. The bot's own exit of {_monotonic() - listed[0][0]:.0f} s ago failed without an answer "
                f"but IS on the platform (order {listed[1]}): Freqtrade's own recovery (handle_onexchange_order) books it on its next loop, and the position carries no stop until then. "
                f"NOT an exit at market")
        change = self._own_size_change(pair)
        lagging = change is not None and change[0] is not None and held is not None and self._api.same_position_size(pair, held, change[0])
        if lagging and change[1] < STOP_SIZE_LAG_GRACE:
            return TemporaryError(
                f"Ouinex: {sizes}: that is the size from BEFORE the bot's own change of {change[1]:.0f} s ago (a partial exit, a fill: the platform's position row has not caught up), and "
                f"the position carries no stop until it does. NOT an exit at market: Freqtrade sets its stop on its next loop, and exits only if the platform still shows that size "
                f"{STOP_SIZE_LAG_GRACE:.0f} s after the change")
        past = (f" It is still the size from before the bot's own change of {change[1]:.0f} s ago: past the {STOP_SIZE_LAG_GRACE:.0f} s a lagging position row is given, it is taken as "
                f"final." if lagging else "")
        return InvalidOrderException(
            f"Ouinex: {sizes}, and the position carries NO stop at all: a stop on the platform covers the whole position, so none can be set for the trade alone.{past} Freqtrade exits "
            f"the trade at market (its emergency exit, capped at the position by the connector). Another position on this instrument in this wallet (by hand, another bot)? "
            f"Several strategies need one sub-wallet each")

    def _amount_to_contracts(self, pair: str, amount: float) -> float:
        """coins -> contracts, cleaned of float noise. Freqtrade stores coins = contracts x rate (0.01 x 1.12051 = 0.011205099999999999),
        and coins / rate then gives 0.009999999999999998: rounded DOWN to the 0.01 step that is 0.0, and the exit of a whole position was
        refused. Ten decimals is far below any platform step."""
        return round(super()._amount_to_contracts(pair, amount), 10)

    # ------------------------------------------------------------------ wallet

    def _log_wallet(self) -> None:
        """Log the wallet this bot trades in (the id only, never a name). Live: resolved now, so a wrong name or id fails at
        start-up and not at the first order; dry-run: nothing is requested."""
        configured = self._api.configured_wallet()
        if configured.lower() == "all":
            raise OperationalException("exchange.ccxt_config.options.walletId 'all' is for reads: name ONE wallet (its id, its name, or MAIN)")
        if self._config["dry_run"]:
            known = configured == "MAIN" or WALLET_ID_PATTERN.match(configured)
            logger.info("Ouinex wallet (dry-run, nothing is sent): %s", configured if known else "set by name, resolved at the first live run")
            return
        try:
            wallet = self._api.resolve_wallet()
        except BadRequest as e:
            raise OperationalException(f"Ouinex wallet: {e}") from e
        logger.info("Ouinex wallet used by this bot: %s", wallet)
        if wallet == "MAIN":
            logger.info("Ouinex: this bot trades the main wallet: fine for a single strategy. Do not trade its pairs by hand in this wallet. "
                        "For several strategies, give each one its own sub-wallet (see the wallets section of the account guide: python -m ccxt_ouinex docs account)")

    # ------------------------------------------------------------------ orders

    def _get_params(
        self,
        side: BuySell,
        ordertype: str,
        leverage: float,
        reduceOnly: bool,
        time_in_force: str = "GTC",
    ) -> dict:
        params = super()._get_params(side, ordertype, leverage, reduceOnly, time_in_force)
        # the leverage is MANDATORY on every Ouinex order (there is no account-level setting)
        params["leverage"] = max(int(leverage), 1)
        level = getattr(_entry_leg, "level", None)
        if level is not None and not reduceOnly:  # the provisional stop of the entry Freqtrade is sending now (see _entry_with_provisional_stop)
            params["stopLoss"] = {"triggerPrice": level}
        return params

    def _lev_prep(self, pair: str, leverage: float, side: BuySell, accept_fail: bool = False):
        # nothing to prepare: the leverage travels with each order (see _get_params) and the
        # margin mode is a property of the account, not of an order
        return

    # ------------------------------------------------------------------ leverage

    def get_max_leverage(self, pair: str, stake_amount: float | None) -> float:
        """no tiers: the venue publishes one max leverage per instrument (`limits.leverage.max`)"""
        if self.trading_mode == TradingMode.FUTURES:
            value = self.markets[pair]["limits"]["leverage"]["max"]
            return float(value) if value is not None else 1.0
        return 1.0

    # ------------------------------------------------------------------ funding

    async def _fetch_funding_rate_history(
        self, pair: str, timeframe: str, limit: int, since_ms: int | None = None
    ) -> list[list]:
        """Ouinex publishes the CURRENT funding rate only (`funding_data`), no history and no
        documented interval: there is nothing to download. Returning no candle makes
        `download-data` succeed with an empty funding file; backtests then use the
        `futures_funding_rate` of the config (0 by default in the example configs)."""
        return []

    def get_funding_fees(
        self, pair: str, amount: float, is_short: bool, open_date: datetime
    ) -> float:
        """Live: Freqtrade's own path, `_get_funding_fees_from_exchange` -> `fetch_funding_history(symbol, since)` ->
        sum of `amount` (negative = paid, positive = received). Dry-run: not computed (no rate history,
        sign/interval undocumented): returns 0 without any request instead of letting Freqtrade fetch candles that cannot exist."""
        if not self._config["dry_run"]:
            return super().get_funding_fees(pair, amount, is_short, open_date)
        if not Ouinex._funding_warned:
            Ouinex._funding_warned = True
            logger.warning(
                "Ouinex: funding fees are NOT simulated (no public history, sign and interval of "
                "funding_data undocumented). Paper P&L ignores funding."
            )
        return 0.0

    # ------------------------------------------------------------------ liquidation

    def get_fee(self, symbol: str, order_type: str = "", side: str = "", amount: float = 1, price: float = 1,
                taker_or_maker="maker") -> float:
        """config `fee` when set (an explicit choice: Freqtrade only honours it in dry-run, honoured live too and on the demo), else the RATE OF THE MARKET'S PRODUCT CLASS
        (see SWAP_FEE_BY_CLASS: the connector sets maker and taker on every market). On the demo hosts the market's
        rate is 0 (options.sandboxFees = 'zero', the default; the platform charges no fee there; 'live' keeps the live rates). Do not set one global `fee` when trading products
        with different rates."""
        if self._config.get("fee") is not None:
            return self._config["fee"]
        market = self.markets.get(symbol) or {}
        rate = market.get("taker") if (order_type == "market" or taker_or_maker == "taker") else market.get("maker")
        if rate is not None:
            return rate
        return super().get_fee(symbol, order_type, side, amount, price, taker_or_maker)

    _stop_nonce = 0
    _stop_nonce_lock = threading.Lock()

    @classmethod
    def _next_stop_nonce(cls) -> int:
        """milliseconds, strictly increasing within the process, under a class lock (Freqtrade's API thread and main loop): two stops placed in the same millisecond still get two ids"""
        with cls._stop_nonce_lock:
            cls._stop_nonce = max(int(time.time() * 1000), cls._stop_nonce + 1)
            return cls._stop_nonce

    def _stamp_placement(self, order: dict) -> dict:
        """The timestamp of a pinned stop order = its PLACEMENT time, the `#<ms>` of its id, when that reads as a plausible epoch in milliseconds; otherwise the connector's (the
        position row's updated_at). Freqtrade takes an order's `timestamp` as its order_date on every poll and measures `stoploss_on_exchange_interval` from it
        (Trade.stoploss_last_update_utc): with the row's updated_at, every size change of the position (a DCA, a partial exit, a change outside the bot) restarted that interval
        and delayed the next trailing move by up to one interval (by a whole interval). The adapter, which makes the id, reads it; the connector keeps treating `#<ms>` as an
        opaque nonce."""
        found = SYNTHETIC_STOP_ID.match(str(order.get("id") or ""))
        nonce = found.group("nonce") if found is not None else None
        if nonce is not None and PLACEMENT_MS_FLOOR <= int(nonce) <= int(time.time() * 1000) + 86400000:
            order["timestamp"] = int(nonce)
            order["datetime"] = self._api.iso8601(int(nonce))
        return order

    def _pinned_stop(self, order_id: str):
        """(position id, 'sl', level, id, size or None) for a pinned position-stop id (<position id>:sl@<price>~<size>#<ms>, or the older <position id>:sl@<price>#<ms>
        form), else None (a malformed id is left to the connector, which says why)"""
        try:
            parsed = self._api.parse_synthetic_stop_id(order_id)
        except BadRequest:
            return None
        return parsed if parsed is not None and parsed[1] == "sl" and parsed[2] is not None else None

    def _clear_stop_before_exit(self, pair: str) -> dict | None:
        """An order that closes or reduces the position: clear EVERY closing leg the position carries (its stop-loss and its take-profit) BEFORE it is sent (a resting or limit exit
        is not reduce-only on the platform: with a leg still set, the exit could fill after the leg fired and reverse a flat wallet). Live mode always, whatever `stoploss_on_exchange`
        says: a stop set by an earlier run, or by hand in the app, fires the same way. Synchronous:
          * no open position (already closed, typically by its stop): InvalidOrderException, no exit; Freqtrade books the stop from its next poll of the still-open stop order;
          * the clear fails: the error is raised and the exit is NOT sent, Freqtrade retries on its next loop;
          * the position closed between the read and the clear (the connector re-reads under its write lock): InvalidOrderException as above.
        -> (what was cleared, {'position': the raw position row, 'stop_loss': level or None, 'take_profit': level or None} (the levels the connector read under its write lock), None
        when nothing was set; the position's size read, contracts, None in dry-run). Not covered: a trailing PRESET of the position (the position row does not carry it; reading it
        would be one more request per exit)."""
        if self._config["dry_run"]:
            return None, None
        try:
            rows = [p for p in self._api.fetch_positions([pair]) if p.get("symbol") == pair]
            if not rows:
                raise InvalidOrderException(f"Ouinex: no open position on {pair} (already closed, typically by its stop): no exit order is sent, the stop is booked from its own state")
            if len(rows) > 1:
                raise InvalidOrderException(f"Ouinex: {len(rows)} open positions on {pair} (several wallets?): the stop cannot be cleared unambiguously, no exit order is sent")
            stop, take = rows[0].get("stopLossPrice"), rows[0].get("takeProfitPrice")
            held = rows[0].get("contracts")
            if stop is None and take is None:
                return None, held  # no leg set: nothing to clear
            leg = "sltp" if (stop is not None and take is not None) else ("sl" if stop is not None else "tp")
            result = self._api.cancel_order(self._api.synthetic_stop_id(rows[0]["id"], leg), pair)
        except InvalidOrderException:
            raise
        except ccxt.InvalidOrder as e:
            raise InvalidOrderException(f"Ouinex: the stop of {pair} could not be cleared ({e}): the exit order is NOT sent") from e
        except ccxt.DDoSProtection as e:
            raise DDosProtection(e) from e
        except ccxt.BaseError as e:
            raise TemporaryError(f"Ouinex: the stop of {pair} could not be cleared ({e.__class__.__name__}: {e}): the exit order is NOT sent, Freqtrade retries on its next loop") from e
        info = (result or {}).get("info") or {}
        if (result or {}).get("status") == "closed" or info.get("cancelled_with_position"):
            raise InvalidOrderException(f"Ouinex: the position of {pair} was closed (by its stop) while the exit was prepared: no exit order is sent")
        levels = info.get("cleared_levels") or {}
        if not info.get("cleared") or not levels:
            return None, held  # emptied in between (read again under the connector's lock): nothing was cleared
        logger.info("Ouinex: %s of %s cleared before its exit (a resting exit is not reduce-only on the platform)",
                    " and ".join(f"{name.replace('_', '-')} {level}" for name, level in sorted(levels.items())), pair)
        return {"position": rows[0].get("info") or {}, "stop_loss": levels.get("stop_loss"), "take_profit": levels.get("take_profit")}, held

    def _rearm_after_partial_exit(self, pair: str, ordertype: str, amount: float, held: float | None, order: dict, cleared: dict) -> None:
        """A PARTIAL MARKET exit that the platform holds as final (filled, or ended without filling: either way it can no longer fill) gets the level(s) cleared for it set again AT
        ONCE on what is left (_restore_stop: the same levels, stop-loss and take-profit, on the same position id): the position is without a stop for the clear, the exit and one
        read of it (a few seconds), instead of until Freqtrade's next stop check (about one loop). Freqtrade's own stop order still
        holds the old size: once it has booked the exit fill its poll reads that order `canceled` (the platform's size is then the trade's) and it sets its own level for the new
        size over this one, in place; a stop that fires before that is booked from that order (`closed`, whatever its size). NEVER after a full exit (nothing left), a limit exit
        (a resting exit that fills after a stop fire is the reversal the clear exists to prevent) or an exit whose final state could not be read (Freqtrade sets the stop on its next
        loop, as before). The exit WAS sent: nothing here raises, a failure is a WARNING."""
        try:
            if ordertype != "market" or held is None or ((order or {}).get("info") or {}).get("capped_to_position"):
                return
            asked, before = self._api.position_size(pair, self._amount_to_contracts(pair, amount)), self._api.position_size(pair, held)
            if asked is None or before is None or asked >= before or self._api.same_position_size(pair, asked, before):
                return  # the whole position (or more, capped by the connector): nothing left to protect
            if not self._exit_is_final(pair, order):
                logger.info("Ouinex: the partial exit of %s is not read as final yet: its stop is set again by Freqtrade on its next loop", pair)
                return
            self._restore_stop(pair, cleared, partial_exit=True)
        except Exception as e:  # noqa: BLE001  the exit went out: Freqtrade must book it, whatever happens here
            logger.warning("Ouinex: after the partial exit of %s, its stop could not be set again at once (%s: %s): Freqtrade sets it on its next loop", pair, type(e).__name__, e)

    def _refuse_a_stop_under_a_resting_exit(self, pair: str) -> None:
        """No stop is set under the bot's own LIMIT exit that may still rest: the exit forced through the REST API, that Freqtrade's main loop has not booked yet (its copy of the trade
        has no open order, so it reads the stop cleared for the exit `canceled` and asks for a new one, for the size the platform still shows). If that stop fired first, the resting exit
        would later fill on a flat wallet and open a reversed position: the very reversal the clear before an exit prevents. Live mode only. The latest own exit of the pair at most
        STOP_SIZE_LAG_GRACE seconds old that returned an order and is a limit is read (one request; none at all when there is no such exit, the common path): still open, or unreadable
        (fail safe) -> TemporaryError, Freqtrade tries again on its next loop (no exit at market: it is an ExchangeError). Once Freqtrade has booked its open exit order it creates no stop
        while the order is open (its own rule); once the order is final the stop is set as usual."""
        if self._config["dry_run"]:
            return
        now = _monotonic()
        found = [event for event in (self._size_events or {}).get(pair, []) if now - event[0] <= STOP_SIZE_LAG_GRACE and event[3] is not None and event[4] == "limit"]
        if not found:
            return
        when, order_id = found[-1][0], found[-1][3]
        try:
            read = self._api.fetch_order(order_id, pair)
        except ccxt.BaseError as e:
            raise TemporaryError(f"Ouinex: the bot's own limit exit {order_id} of {now - when:.0f} s ago on {pair} could not be read ({e.__class__.__name__}: {e}): it may still be resting on the "
                                 f"platform, and no stop is set under a resting exit (if it fired first, the exit would later fill on a flat wallet and open a reversed position). Freqtrade "
                                 f"tries again on its next loop") from e
        if (read or {}).get("status") in ("closed", "canceled", "cancelled", "rejected", "expired"):
            return
        raise TemporaryError(f"Ouinex: the bot's own limit exit {order_id} of {now - when:.0f} s ago is still resting on the platform, and Freqtrade has not booked it yet: no stop is set under a "
                             f"resting exit, because if it fired first, the exit would later fill on a flat wallet and open a reversed position. Freqtrade tries again on its next loop")

    def _exit_is_final(self, pair: str, order: dict) -> bool:
        """is the exit order final on the platform (it can no longer fill)? Its raw status in the create answer, else up to EXIT_FINAL_READS reads of the order; an order the
        platform cannot find (OrderNotFound, after the connector's own list scan) is not read again"""
        raw = str(((order or {}).get("info") or {}).get("status") or "")
        if raw in ("completed", "cancelled", "canceled", "rejected", "partially_filled"):  # partially_filled: a market order is IOC, the rest is cancelled
            return True
        if not (order or {}).get("id"):
            return False
        for attempt in range(EXIT_FINAL_READS):
            started = time.monotonic()
            try:
                read = self._api.fetch_order(order["id"], pair)
            except ccxt.OrderNotFound:
                return False
            except ccxt.BaseError:
                read = None
            if read is not None and read.get("status") in ("closed", "canceled", "cancelled", "rejected", "expired"):
                return True
            if attempt + 1 < EXIT_FINAL_READS:
                _sleep(max(0.0, EXIT_FINAL_DELAY - (time.monotonic() - started)))
        return False

    @staticmethod
    def _refused_without_ambiguity(e: Exception) -> bool:
        """an exit error after which NOTHING was placed for sure (the stop cleared for it is then set again, see _restore_stop). Only these, each checked in the connector's code:
          * InvalidOrderException, InsufficientFundsError: the platform refused the order (its own validation answer), or the connector or Freqtrade refused it before sending;
          * a TemporaryError caused by ccxt.OperationRejected: raised ONLY by the connector's GraphQL error mapping, on the platform's own answer: MarketClosed ("Trading is disabled
            for", the platform's refusal of an order on a closed or disabled product) and the rejection returned when two requests on the same wallet collide;
          * a TemporaryError caused by ccxt.RateLimitExceeded raised from an HTTP 429 (`http_status`, set by the connector): the platform's rate limiter turned the request away
            before it was processed. NOT the GraphQL GQL_ERR.THROTTLE.SOFT_LOCK (the same class, but where the platform raises it is not documented).
        None of them when the platform's answer ALSO carried data (`answered_with_data`, set by the connector): that request was processed. Everything else (a network cut, a
        timeout, ExchangeNotAvailable, an unknown GraphQL error, OperationalException) is ambiguous: the exit may have gone through."""
        cause = e.__cause__
        if getattr(cause, "answered_with_data", False):
            return False
        if isinstance(e, InvalidOrderException):
            return True
        if isinstance(cause, ccxt.OperationRejected):
            return True
        return isinstance(cause, ccxt.RateLimitExceeded) and getattr(cause, "http_status", None) == 429

    def _restore_stop(self, pair: str, cleared: dict, partial_exit: bool = False) -> None:
        """The exit was REFUSED without ambiguity (see _refused_without_ambiguity: nothing was placed, the position is as it was), or, with partial_exit, a PARTIAL market exit is
        final on the platform (see _rearm_after_partial_exit: what is left is the same position, same id): the level(s) cleared for it are set again, exactly, on the position
        (update_open_margin_position, under the connector's write lock). Same level and same size: the pinned stop order Freqtrade still holds reads
        `open` again. A failed restore is a WARNING naming the pair and the levels; the caller raises the EXIT's own error in every case (Freqtrade sets its stop again on its next loop,
        from a poll that then reads `canceled`).
        The connector's check of a level against the book (the one `create_order` makes for a new stop) is NOT made here, on purpose: these levels were on the position seconds ago, and
        had they not been cleared the platform would have fired them the moment the market crossed them. One the market has crossed since is refused by the platform itself (a
        stop-loss through the book: STOP_LOSS_OUT_OF_BOUNDS, then the warning below) or fires at once, which is what the position would have done anyway; refusing it here would only
        leave the position with no stop at all, after one more request without one."""
        sl, tp = cleared.get("stop_loss"), cleared.get("take_profit")
        what = "the partial exit of %s filled" if partial_exit else "the exit of %s was refused"
        try:
            with self._api.write_lock(self._api.resolve_wallet()):
                self._api.update_position_stop(cleared["position"], sl, tp, ())
        except Exception as e:  # noqa: BLE001  whatever went wrong, the exit's own error (or its order) is what Freqtrade must see
            logger.warning("Ouinex: " + what + ", and its stop-loss %s / take-profit %s, cleared for that exit, could NOT be set again (%s: %s): the position has no stop "
                           "until Freqtrade sets one on its next loop", pair, sl, tp, type(e).__name__, e)
            return
        logger.info("Ouinex: " + what + ": stop-loss %s / take-profit %s set again on the position" + (" (on what is left, at once)" if partial_exit else ""), pair, sl, tp)

    def create_stoploss(self, pair: str, amount: float, stop_price: float, order_types: dict, side: BuySell, leverage: float):
        """Freqtrade's own create_stoploss, which sends create_order(type market, params {stopLossPrice, reduceOnly}): the connector sets the position's stop_loss IN PLACE (whole
        position, the level checked against the platform's book NOW: a level already through the market is InvalidOrder and Freqtrade exits at market). The order comes back
        under the id <position id>:sl, made unique per placement here: `@<price>~<size>#<ms>`, the level, the size of the position it was set for (contracts) and a nonce (two
        placements at the same level must differ, Freqtrade's order table is unique on the id). Freqtrade keeps one order per placement and finds it again by id, so a re-created stop
        (trailing, DCA) must not reuse the id of the replaced one; the connector reads a pinned id as 'open only while the position's stop is still at that price, on a position of
        that size'.
        A refusal of the SIZE alone (`size_mismatch` on the connector's error: the position on the platform is not the trade's amount):
          * within STOP_SIZE_RETRY_WINDOW seconds of a size change the bot knows of (the position row can lag a partial exit or a DCA fill), it is read again, see
            STOP_SIZE_RETRY_*; outside that window it is not (a size that differs then will not come, and the wait would slow Freqtrade's whole loop on every stop check);
          * once it will not be read again: the position carries a stop (a trailing raise, a re-base) -> TemporaryError: that level stays on the platform, Freqtrade tries again on
            its next loop. It carries NO stop at all (a first stop, or one the exit cleared):
              - LAG: the platform still shows the size from BEFORE the bot's own latest change (a partial exit, a DCA fill; see _own_size_change) and that change is less than
                STOP_SIZE_LAG_GRACE seconds old -> TemporaryError, Freqtrade tries again on its next loop (no further wait here);
              - anything else (a position netted with one the bot does not own, an unknown size, a lag older than the grace) -> InvalidOrderException, on which Freqtrade exits the
                trade at market (emergency_exit; the connector caps that reduce-only exit at the position), never a trade left with no stop anywhere.
        NO position at all on the platform (the connector's `no_open_position`) less than STOP_SIZE_LAG_GRACE seconds after the trade's entry filled: the row of a new position lags its
        fill -> TemporaryError, never an exit at market of the new position. Later, the usual InvalidOrderException.
        A refusal by the platform that executed nothing and says to try again (ccxt.OperationRejected: two requests on the same wallet that collided, a product closed for trading) is TemporaryError, never the
        InvalidOrderException Freqtrade maps it to (on which it would exit the trade at market): the level the position carries stays, Freqtrade tries again on its next loop.
        BEFORE anything is sent: the bot's own LIMIT exit of the last STOP_SIZE_LAG_GRACE seconds that is still open on the platform (read once, see _refuse_a_stop_under_a_resting_exit)
        -> TemporaryError, never a stop under a resting exit."""
        self._refuse_a_stop_under_a_resting_exit(pair)
        first = time.monotonic()
        tries = 0
        recent = None  # whether the size changed within the window: looked up at the first size refusal only
        while True:
            started = time.monotonic()
            try:
                order = super().create_stoploss(pair, amount, stop_price, order_types, side, leverage)
                break
            except (InvalidOrderException, TemporaryError, ccxt.OperationRejected) as e:
                rejected = e if isinstance(e, ccxt.OperationRejected) else e.__cause__
                if isinstance(rejected, ccxt.OperationRejected):
                    # Freqtrade maps ccxt.OperationRejected to InvalidOrderException, on which it EXITS the trade at market (emergency_exit). The connector raises that class
                    # only on the platform's own answer: the rejection of two requests that collided on the same wallet or a product closed for trading ("Trading is disabled for": an exit at market would be refused too).
                    # The level the position carries stays, and Freqtrade tries again on its next loop (TemporaryError), as for any other transient failure
                    raise TemporaryError(f"Ouinex: the stop of {pair} was turned away by the platform ({type(rejected).__name__}: {rejected}): the stop is NOT "
                                         f"moved, the level the position carries now (if any) stays. Freqtrade tries again on its next loop") from rejected
                if getattr(e.__cause__, "no_open_position", False):  # set by the connector: the platform shows no position at all on the pair
                    age = self._entry_fill_age(pair)
                    if age is not None and age < STOP_SIZE_LAG_GRACE:
                        # the row of a NEW position lags its entry fill: an exit at market now would be refused (nothing to sell) or, once the row shows up, SELL the new
                        # healthy position. Freqtrade sets its stop on its next loop
                        raise TemporaryError(f"Ouinex: no open position on {pair} yet, {age:.0f} s after the trade's entry filled (the platform's position row has not caught up): "
                                             f"the stop is set on Freqtrade's next loop. After {STOP_SIZE_LAG_GRACE:.0f} s with still no position, the usual handling") from e.__cause__
                    raise
                mismatch = getattr(e.__cause__, "size_mismatch", None)  # set by the connector on a refusal of the size alone (whole_position_quantity)
                if mismatch is None:
                    raise
                if recent is None:
                    recent = self._size_changed_recently(pair)
                tries += 1
                wait = max(0.0, STOP_SIZE_RETRY_DELAY - (time.monotonic() - started))  # tries start about one second apart whatever the pace (the wait is the delay minus the time the read took)
                if not recent or tries > STOP_SIZE_RETRIES or time.monotonic() + wait - first > STOP_SIZE_RETRY_BUDGET:
                    raise self._size_refusal(pair, mismatch, tries > 1) from e.__cause__
                logger.info("Ouinex: the %s position reads %s, the stop is for %s (the position row lags a size change by a few seconds): read again",
                            pair, mismatch.get("held"), mismatch.get("asked"))
                _sleep(wait)
        if not self._config["dry_run"] and isinstance(order, dict) and str(order.get("id", "")).endswith(":sl") and order.get("stopLossPrice") is not None:
            # the size Freqtrade asked for, in contracts, on the amount grid (position_size: the rounding the connector compared it with, and will compare the pin with)
            size = self._api.number_to_string(self._api.position_size(pair, self._amount_to_contracts(pair, amount)))
            order["id"] = f"{order['id']}@{order['stopLossPrice']}~{size}#{self._next_stop_nonce()}"
            self._stamp_placement(order)
        return order

    def _read_stop(self, order_id: str, pair: str, params: dict | None = None):
        """Freqtrade stops trailing a stop it sees as triggered by reading `status_stop` at the TOP LEVEL of the order; the connector
        keeps the stop's own status in `info.status` ('triggered' once the position was closed by it, with the closing fill on the order itself)"""
        order = self._stamp_placement(super().fetch_stoploss_order(order_id, pair, params))
        raw = (order.get("info") or {}).get("status")
        if raw in ("triggered", "completed") and order.get("status_stop") is None:
            order["status_stop"] = "triggered"
        return order

    def fetch_stoploss_order(self, order_id: str, pair: str, params: dict | None = None):
        """Freqtrade's POLL of its stop. A placement whose only change is the SIZE of the position (the connector reads it `canceled`, info.size_changed: the stop is still set at that
        level, covering the whole position) answers `canceled` ONLY when the change is the trade's own and Freqtrade can act on it now: the platform's size equals the open trade's
        amount (in contracts, the connector's same_position_size) and the trade has no open order. Freqtrade then sets its stop again at trade.stop_loss for the new size (DCA
        re-base). Otherwise it answers `open`, info[STOP_KEPT_KEY] saying why:
          * 'open_order': the trade has an open order (a resting DCA limit entry that filled in part, a resting exit). Freqtrade sets no stop while an order of the trade is open
            (stoploss_blocks_assets): `canceled` would only drop the order from its table while the level is live on the platform, and a fire would no longer be booked as
            stoploss_on_exchange. Once that order is closed and booked, the next poll compares again;
          * 'outside_change': the platform's size is not the trade's: the position was changed OUTSIDE the bot (in the app, by another bot on the wallet, by the platform). A stop for
            the trade's amount would be refused (the stop covers the whole position) and the refusal would end in an exit at market or a stop check failing on every loop. The stop
            stays at its level, Freqtrade keeps polling it (a fire is booked), stoploss_adjust stops trailing it, and ONE WARNING per pair and size says so;
          * 'own_exit': the adapter's own exit, sent less than STOP_SIZE_LAG_GRACE (60 s) ago, not yet booked on the copy of the trade this poll sees (Freqtrade's REST thread exits
            under its lock; the main loop, waiting on that lock, polls right after the thread releases it, with a copy of the trade read before the exit, refreshed at the commit
            ending that pass): the platform's size is smaller, the trade's amount is still the size from before the exit. The stop that was cleared and set again stays, no WARNING;
            Freqtrade books the exit, the next poll reads `canceled` and it re-bases. The adapter keeps its exits of the last 60 s with their amounts (several exits in a row are
            covered: the platform may not be lower than the size before minus all of them), for the current trade only, and counts ONLY those that returned an order (Freqtrade has an
            order for them and will book them: an exit that failed ambiguously may never be booked, it ends in the exit at market of the rest at the first stop check) and ignores an
            exit refused without ambiguity (nothing changed);
          * 'no_trade': Freqtrade's database has no open trade of the pair to compare with: kept as it is."""
        order = self._read_stop(order_id, pair, params)
        info = order.get("info") or {}
        if not self._config["dry_run"] and order.get("status") == "canceled" and info.get("size_changed"):
            kept = self._why_keep_a_resized_stop(pair, info)
            if kept is not None:
                order["status"] = "open"
                order["info"] = dict(info, **{STOP_KEPT_KEY: kept})
        return order

    @staticmethod
    def _open_trade(pair: str):
        """Freqtrade's open trade of the pair, None when there is none or the trades database is not available (the exchange is built BEFORE it)"""
        try:
            from freqtrade.persistence import Trade
            trades = Trade.get_trades_proxy(pair=pair, is_open=True)
        except Exception:  # noqa: BLE001
            return None
        return trades[0] if trades else None

    def _why_keep_a_resized_stop(self, pair: str, info: dict) -> str | None:
        """see fetch_stoploss_order: None when the size change is the trade's own (re-created by Freqtrade), else why the stop stays"""
        trade = self._open_trade(pair)
        if trade is None:
            return "no_trade"
        if trade.has_open_orders:
            return "open_order"
        platform = info.get("position_amount")
        mine = self._amount_to_contracts(pair, trade.amount)
        if self._api.same_position_size(pair, platform, mine):
            return None
        if self._own_exit_not_booked(pair, mine, platform):
            return "own_exit"   # the trade copy this poll sees has not booked the bot's own exit(s) yet (Freqtrade's REST thread exits under its lock): not a change outside the bot
        if self._outside_warned is None:
            self._outside_warned = set()
        key = (pair, self._api.position_size(pair, platform))
        if key not in self._outside_warned:
            self._outside_warned.add(key)
            logger.warning("Ouinex: the %s position on the platform is %s contracts, the bot's trade holds %s: the position was changed OUTSIDE the bot (in the app, by another bot "
                           "on this wallet, or by the platform). Its stop stays on the platform at %s and covers the whole position; the bot can no longer move it (no trailing, no "
                           "new level after a DCA) while the sizes differ. Restore or close that position yourself; with several strategies, one sub-wallet each keeps them out of each other's positions",
                           pair, key[1], mine, info.get("stop_loss"))
        return "outside_change"

    def stoploss_adjust(self, stop_loss: float, order: dict, side: str) -> bool:
        """Freqtrade's trailing decision (handle_trailing_stoploss_on_exchange). False for a stop answered `open` because the position was changed outside the bot
        (info[STOP_KEPT_KEY] 'outside_change', see fetch_stoploss_order; 'own_exit' holds the move too, with no warning, until Freqtrade books its own exit: normally the next poll, at most STOP_SIZE_LAG_GRACE): a new level would be set for the trade's size, which the position no longer has, and the connector would
        refuse it on every loop (a read-only cancel and a refused create, about 2 requests per loop). The stop stays at its level until the sizes match again. Each time Freqtrade
        WANTS the stop moved meanwhile (its own decision on that order, Freqtrade's stoploss_adjust), a WARNING names the level it wanted and the level kept, at most once every
        OUTSIDE_HOLD_WARNING_EVERY seconds per pair: a trailing stop that silently stopped trailing is a risk the user must see."""
        info = (order or {}).get("info") or {}
        if info.get(STOP_KEPT_KEY) == "outside_change":
            if super().stoploss_adjust(stop_loss, order, side):
                self._warn_move_held_back(order, stop_loss, info)
            return False
        if info.get(STOP_KEPT_KEY) == "own_exit":
            return False
        return super().stoploss_adjust(stop_loss, order, side)

    def _warn_move_held_back(self, order: dict, wanted: float, info: dict) -> None:
        pair = order.get("symbol")
        if self._outside_held is None:
            self._outside_held = {}
        last = self._outside_held.get(pair)
        if last is not None and _monotonic() - last < OUTSIDE_HOLD_WARNING_EVERY:
            return
        self._outside_held[pair] = _monotonic()
        logger.warning("Ouinex: Freqtrade wants the stop of %s at %s, it stays at %s on the platform: the position was changed OUTSIDE the bot (%s contracts on the platform, the "
                       "bot's stop was set for %s), and the bot does not move a stop that covers what it does not own. Restore or close that position yourself; the stop moves again "
                       "once the sizes match (this warning repeats at most every %d minutes while it lasts)", pair, wanted, order.get("stopLossPrice"),
                       info.get("position_amount"), info.get("pinned_amount"), int(OUTSIDE_HOLD_WARNING_EVERY // 60))

    def _stop_state(self, order_id: str, pair: str, amount: float | None = None):
        """the READ-ONLY 'cancel' of a pinned position stop: its real current state (open / canceled / closed with fill and fee), nothing is sent but reads. Carries an amount and a fee
        dict so that Freqtrade finds the result usable and does not read it again. A failed read raises (Freqtrade keeps the stop and polls it again).
        ONE difference with the poll: a placement whose only change is the SIZE of the position (an entry fill, DCA: the stop is still set at that level, now covering more or
        less) ALWAYS answers `open` here; the poll (fetch_stoploss_order) answers `canceled` for it once the change is the trade's own. Freqtrade cancels right after an entry fill
        and sets no new stop then; it does on its next stop check, which polls first and re-creates at once when the poll reads `canceled`. Answering `open` here keeps the order in
        Freqtrade's table until that check, so a stop the platform fires in between is still booked from the poll (`closed`, stoploss_on_exchange) instead of leaving Freqtrade with
        no stop order for a position that is gone."""
        order = self._read_stop(order_id, pair)
        if order.get("status") == "canceled" and (order.get("info") or {}).get("size_changed"):
            order["status"] = "open"  # set at that level on the platform: the next poll answers `canceled` and Freqtrade re-creates the stop for the new size in the same check
        if order.get("fee") is None:
            order["fee"] = {}
        if order.get("amount") is None and amount is not None:
            order["amount"] = amount
        return order

    def cancel_stoploss_order(self, order_id: str, pair: str, params: dict | None = None):
        if self._config["dry_run"] or self._pinned_stop(order_id) is None:
            result = super().cancel_stoploss_order(order_id, pair, params)
            if isinstance(result, dict) and result.get("fee") is None and result.get("status") in ("canceled", "cancelled"):
                result["fee"] = {}   # a cancel has no fee: with {} Freqtrade finds the result usable and does not re-read the order
            return result
        return self._stop_state(order_id, pair)

    def cancel_stoploss_order_with_result(self, order_id: str, pair: str, amount: float):
        """Freqtrade's cancel of a stop, with the result it books. A pinned position stop is NEVER cleared here (see the module docstring): the answer is its real state, `open` while the
        stop is still set at that level (Freqtrade keeps polling it), `canceled` once replaced or cleared, `closed` with the fill and the fee when the position was closed by it."""
        if self._config["dry_run"] or self._pinned_stop(order_id) is None:
            return super().cancel_stoploss_order_with_result(order_id, pair, amount)
        return self._stop_state(order_id, pair, amount)

    def get_liquidation_price(self, pair: str, open_rate: float, is_short: bool, amount: float, stake_amount: float,
                              leverage: float, wallet_balance: float, open_trades: list | None = None) -> float | None:
        """Live: Freqtrade reads `liquidationPrice` from `fetch_positions`. The venue exposes none, so live there is NO estimate (None, see below). Dry-run uses the CROSS estimate
        (`dry_run_liquidation_price`) with Freqtrade's own liquidation buffer. If the venue ever returns one, it wins."""
        price = super().get_liquidation_price(pair, open_rate, is_short, amount, stake_amount, leverage,
                                              wallet_balance, open_trades)
        if price is not None or self._config["dry_run"] or self.trading_mode != TradingMode.FUTURES:
            return price
        # Live + cross: Freqtrade passes wallet_balance = 0 (freqtrade/leverage/liquidation_price.py only fills it in
        # dry-run, it expects the venue to give the price). An estimate on 0 puts the liquidation
        # ABOVE the entry and Freqtrade would exit right after the fill ("liquidation"). The venue publishes no liquidation
        # price and its rules are not confirmed, so there is no estimate in live: the venue's own liquidation stays the
        # only one, and Freqtrade never exits on a guess.
        return None

    def dry_run_liquidation_price(
        self,
        pair: str,
        open_rate: float,
        is_short: bool,
        amount: float,
        stake_amount: float,
        leverage: float,
        wallet_balance: float,
        open_trades: list,
    ) -> float | None:
        """CROSS, per wallet. capital(P) = wallet + floating P&L of the other positions
        + P&L of this one at price P; liquidation estimated where capital = LIQUIDATION_RATIO x the used margin
        (sum of the margins of all open positions). Solved for P.
        Other positions are valued at the last exit rate Freqtrade already holds in cache (no
        request is made), falling back on their open rate. Freqtrade's `liquidation_buffer` is applied by the caller."""
        if self.margin_mode != MarginMode.CROSS or self.trading_mode != TradingMode.FUTURES:
            raise OperationalException("Ouinex supports cross-margin futures only")
        if not amount:
            return None
        used_margin = stake_amount
        other_pnl = 0.0
        for trade in open_trades:
            if trade.pair == pair or not trade.has_open_position:
                continue
            used_margin += trade.stake_amount
            with self._cache_lock:
                mark = self._exit_rate_cache.get(trade.pair)
            mark = mark or trade.open_rate
            signed = (trade.open_rate - mark) if trade.is_short else (mark - trade.open_rate)
            other_pnl += signed * trade.amount
        # loss this position can still take before capital falls to LIQUIDATION_RATIO x the used margin (negative = room to spare)
        room = LIQUIDATION_RATIO * used_margin - wallet_balance - other_pnl
        move = room / amount
        return open_rate - move if is_short else open_rate + move


def register() -> type:
    """Make `ouinex` known to Freqtrade everywhere it looks. Idempotent. Returns the Freqtrade class."""
    import freqtrade.exchange as ft_exchange

    register_ccxt()                                   # ccxt.ouinex (sync: private API + start-up check) / ccxt.async_support.ouinex (candles) + `exchanges` lists
    ft_exchange.Ouinex = Ouinex                       # where ExchangeResolver looks (`getattr(freqtrade.exchange, "Ouinex")`)
    # ccxt.pro is left alone on purpose: with no `ccxt.pro.ouinex`, Freqtrade falls back on
    # ccxt.async_support, and with ws_enabled False it never opens a websocket.
    return Ouinex


def main() -> None:
    """console script `freqtrade-ouinex`: register(), then hand over to Freqtrade's own entry point"""
    register()
    from freqtrade.main import main as freqtrade_main
    freqtrade_main()


if __name__ == "__main__":
    main()
