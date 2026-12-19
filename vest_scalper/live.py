"""Paper and live trading runner for Vest.

  paper: real-time Vest market data, simulated fills (no orders sent, no keys needed).
  live:  real-time data and REAL orders on the account your API key belongs to.

Every ``poll_seconds`` the loop reads the order book (WebSocket, REST fallback),
feeds newly completed 1-minute klines to the same TradingEngine the backtester
uses, and lets the engine run its between-bar safety checks.
"""

from __future__ import annotations

import csv
import logging
import signal
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

import requests

from .backtest import build_engine, market_from_config, sim_broker
from .broker.vest_client import VestClient, VestError, account_equity, account_positions
from .config import config_warnings
from .broker.vest_live import AccountCache, VestBroker
from .engine import EngineEvent, TradingEngine
from .models import Bar, Market, TradeRecord
from .risk import PropState, PropTracker

log = logging.getLogger("vest_scalper.runner")
ONE_MIN = timedelta(minutes=1)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def account_file(base: str, suffix: str) -> str:
    """state/vest_prop_state.json + "_0xabc" -> state/vest_prop_state_0xabc.json"""
    p = Path(base)
    return str(p.with_name(f"{p.stem}{suffix}{p.suffix}"))


class TradeJournal:
    FIELDS = ["trading_day", "symbol", "strategy", "side", "size", "entry_time", "entry_price", "exit_time",
              "exit_price", "gross_pnl", "fees", "net_pnl", "r_multiple", "exit_reason", "reason"]

    def __init__(self, path: str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            with self.path.open("w", newline="", encoding="utf-8") as fh:
                csv.writer(fh).writerow(self.FIELDS)

    def write(self, t: TradeRecord) -> None:
        with self.path.open("a", newline="", encoding="utf-8") as fh:
            csv.writer(fh).writerow([
                t.trading_day, t.symbol, t.strategy, t.side.name, f"{t.size:.8g}", t.entry_time.isoformat(),
                f"{t.entry_price:.8g}", t.exit_time.isoformat(), f"{t.exit_price:.8g}", f"{t.gross_pnl:.2f}",
                f"{t.fees:.2f}", f"{t.net_pnl:.2f}", f"{t.r_multiple:.2f}", t.exit_reason, t.reason,
            ])


class Runner:
    def __init__(
        self,
        cfg: dict,
        client: VestClient,
        mode: str = "paper",
        flatten_on_exit: bool = True,
        feed=None,
        now_fn: Callable[[], datetime] = utcnow,
        sleep=time.sleep,
        mono_fn: Callable[[], float] = time.monotonic,
    ):
        if mode not in ("paper", "live"):
            raise ValueError("mode must be 'paper' or 'live'")
        self.cfg = cfg
        self.client = client
        self.mode = mode
        self.flatten_on_exit = flatten_on_exit
        self.lc = cfg.get("live", {})
        self.poll = float(self.lc.get("poll_seconds", 2))
        self.symbols: list[str] = list(cfg["markets"]["symbols"])
        self.feed = feed
        self.now = now_fn
        self.sleep = sleep
        self.mono = mono_fn
        self._stop = False
        self.engine: Optional[TradingEngine] = None
        self.markets: dict[str, Market] = {}
        self.account_cache: Optional[AccountCache] = None
        self.last_ts: dict[str, Optional[datetime]] = {s: None for s in self.symbols}
        self.prices: dict[str, float] = {}
        self._depth_polled: dict[str, float] = {}
        self.state_file = ""
        self.journal: Optional[TradeJournal] = None
        self.account_id = "paper"
        self._last_status = 0.0
        self._last_reconcile = 0.0

    # ---- setup -----------------------------------------------------------------
    def _load_markets(self) -> None:
        self.markets = self.client.markets(self.symbols)
        for sym, m in self.markets.items():
            cfg_fee = market_from_config(self.cfg, sym).taker_fee
            log.info("%s: price decimals %d, size decimals %d, taker fee %.3f%%, max leverage %.0fx",
                     sym, m.price_decimals, m.size_decimals, m.taker_fee * 100, m.max_leverage)
            if abs(cfg_fee - m.taker_fee) > 1e-9:
                log.info("%s: the exchange's taker fee (%.4f) differs from the backtest config (%.4f). "
                         "Set markets.specs.%s.taker_fee so backtests match.", sym, m.taker_fee, cfg_fee, sym)

    def _prop_rules_check(self) -> None:
        prop = self.cfg.get("prop", {})
        if self.mode == "live" and prop.get("enabled", True) and not prop.get("rules_verified", False):
            raise RuntimeError(
                "prop.enabled is true but prop.rules_verified is false. Check every number in the prop section "
                "of config.yaml against your evaluation's rules page (target, drawdown, daily loss limit, reset "
                "time), then set prop.rules_verified: true. For a personal account set prop.enabled: false."
            )

    def _load_tracker(self, balance: float) -> PropTracker:
        rules = dict(self.cfg.get("prop", {}))
        state = PropTracker.load_state(self.state_file)
        if state is not None:
            log.info("Loaded prop state: balance %.2f, floor %s, status %s", state.balance,
                     f"{state.floor:.2f}" if state.floor is not None else "none", state.status)
            return PropTracker(rules, state)
        if self.mode == "paper":
            rules["starting_balance"] = float(rules.get("starting_balance", 10000.0))
            return PropTracker(rules)
        start = float(rules.get("starting_balance", 10000.0))
        tracker = PropTracker(rules)
        tracker.s.balance = balance
        tracker.s.day_start_balance = tracker.s.day_start_equity = balance
        tracker.s.peak_balance = tracker.s.peak_equity = max(start, balance)
        if rules.get("resume_floor") is not None:
            tracker.s.floor = float(rules["resume_floor"])
        elif tracker.trailing and tracker.s.floor is not None:
            tracker._trail(tracker.s.peak_equity)
        if rules.get("resume_best_day"):
            tracker.s.daily_pnl["prior-best"] = float(rules["resume_best_day"])
        if tracker.enabled and abs(balance - start) > 1.0:
            log.warning("No saved state and the account balance %.2f differs from prop.starting_balance %.2f. "
                        "Using floor %s. Check it on your dashboard and set prop.resume_floor if it differs.",
                        balance, start, f"{tracker.s.floor:.2f}" if tracker.s.floor is not None else "none")
        tracker._check_breach(balance)
        return tracker

    def setup(self) -> None:
        self._prop_rules_check()
        for w in config_warnings(self.cfg):
            log.warning("Config: %s", w)
        self._load_markets()
        if self.mode == "live":
            self.account_cache = AccountCache(self.client, ttl=float(self.lc.get("account_refresh_seconds", 5)),
                                              clock=self.mono)
            acct = self.account_cache.get(0)
            self.account_id = str(acct.get("address") or "live")[:12]
            balance = account_equity(acct)
            open_pos = {s: p for s, p in account_positions(acct).items() if s in self.symbols}
            if open_pos:
                raise RuntimeError(
                    "There are already open positions on " + ", ".join(open_pos) + ". Close them on Vest "
                    "before starting the bot (it only manages positions it opened)."
                )
        else:
            balance = float(self.cfg.get("prop", {}).get("starting_balance", 10000.0))
        suffix = f"_{self.account_id}" + ("" if self.mode == "live" else "_paper")
        self.state_file = account_file(self.lc.get("state_file", "state/vest_prop_state.json"), suffix)
        self.journal = TradeJournal(account_file(self.lc.get("journal_file", "logs/vest_trades.csv"), suffix))
        tracker = self._load_tracker(balance)
        if self.mode == "live" and abs(tracker.balance - balance) >= 0.5:
            log.warning("Saved balance %.2f differs from the Vest account %.2f; using Vest's.",
                        tracker.balance, balance)
            tracker.adjust_balance(balance)

        if self.mode == "live":
            assert self.account_cache is not None
            brokers = {
                sym: VestBroker(
                    self.client, m, self.account_cache, price_source=self.price_of,
                    max_slippage_bps=float(self.lc.get("max_slippage_bps", 25)),
                    fill_timeout=float(self.lc.get("fill_timeout_seconds", 6)),
                    position_poll_seconds=self.poll,
                )
                for sym, m in self.markets.items()
            }
            for sym, b in brokers.items():
                n = b.cancel_all_open()
                if n:
                    log.warning("%s: cancelled %d leftover working order(s)", sym, n)
                if self.lc.get("set_leverage", True):
                    lev = int(min(float(self.lc.get("leverage", 5)), self.markets[sym].max_leverage))
                    try:
                        self.client.set_leverage(sym, lev)
                    except VestError as exc:
                        log.warning("%s: could not set leverage to %dx: %s", sym, lev, exc)
        else:
            brokers = {sym: sim_broker(self.cfg, m) for sym, m in self.markets.items()}

        self.engine = build_engine(self.cfg, self.markets, brokers=brokers, tracker=tracker)
        self.engine.on_trade = self._on_trade
        self.engine.on_event = self._on_event
        t = tracker
        log.info("Account %s | mode=%s | balance %.2f | floor %s | daily limit %s | profit %+.2f / %.2f | %s",
                 self.account_id, self.mode.upper(), t.balance,
                 f"{t.equity_floor:.2f}" if t.equity_floor > -1e300 else "none",
                 f"{t.daily_floor():.2f}" if t.daily_floor() > -1e300 else "none",
                 t.total_profit, t.target, "prop rules ON" if t.enabled else "personal account")

    def warmup(self) -> None:
        assert self.engine is not None
        now = self.now()
        minutes = int(self.lc.get("warmup_minutes", 500))
        for sym in self.symbols:
            if minutes > 500:
                bars = self.client.klines_range(sym, int((now - timedelta(minutes=minutes)).timestamp() * 1000))
            else:
                bars = self.client.klines(sym, "1m")
            bars = [b for b in bars if b.ts + ONE_MIN <= now]
            self.engine.warmup(sym, bars)
            if bars:
                self.last_ts[sym] = bars[-1].ts
                self.prices[sym] = bars[-1].close
            log.info("%s warm-up: %d bars (last %s)", sym, len(bars), bars[-1].ts if bars else None)

    def seed_today(self) -> None:
        eng = self.engine
        assert eng is not None
        eng._maybe_roll_day(self.now())
        eng.risk.restore_counters(eng.risk.t.s.bot)

    # ---- callbacks ----------------------------------------------------------------
    def _on_trade(self, t: TradeRecord) -> None:
        if self.journal is not None:
            self.journal.write(t)
        self._save()

    def _on_event(self, ev: EngineEvent) -> None:
        level = logging.INFO
        if ev.kind in ("error", "flatten", "prop"):
            level = logging.WARNING
        elif ev.kind == "skip":
            level = logging.DEBUG
        log.log(level, "[%s] %s", ev.kind.upper(), ev.message)

    def _save(self) -> None:
        if self.engine is not None and self.state_file:
            t = self.engine.risk.t
            t.s.bot = self.engine.risk.export_counters()
            t.save(self.state_file)

    # ---- market data -------------------------------------------------------------------
    def price_of(self, symbol: str) -> Optional[float]:
        return self.prices.get(symbol)

    def _update_quotes(self) -> None:
        assert self.engine is not None
        for sym in self.symbols:
            q = self.feed.quote(sym) if self.feed is not None else None
            if q is None:
                last = self._depth_polled.get(sym, 0.0)
                if self.mono() - last < 5.0:
                    continue
                self._depth_polled[sym] = self.mono()
                try:
                    bids, asks = self.client.depth(sym, 5)
                except (VestError, requests.RequestException) as exc:
                    log.debug("%s depth: %s", sym, exc)
                    self.engine.spread_bps.pop(sym, None)
                    continue
                if not bids or not asks:
                    continue
                bid, ask = bids[0][0], asks[0][0]
                mid = (bid + ask) / 2
                self.prices[sym] = mid
                self.engine.spread_bps[sym] = (ask - bid) / mid * 1e4 if mid else 0.0
            else:
                self.prices[sym] = q.mid
                self.engine.spread_bps[sym] = q.spread_bps

    def _new_bars(self, now: datetime) -> list[tuple[str, Bar]]:
        out: list[tuple[str, Bar]] = []
        for sym in self.symbols:
            last = self.last_ts.get(sym)
            if last is not None and now < last + 2 * ONE_MIN:
                continue  # the next bar hasn't closed yet
            bars = self.client.klines(sym, "1m")
            done = [b for b in bars if b.ts + ONE_MIN <= now - timedelta(seconds=1)]
            fresh = [b for b in done if last is None or b.ts > last]
            out.extend((sym, b) for b in fresh)
        out.sort(key=lambda x: (x[1].ts, x[0]))
        return out

    # ---- loop -----------------------------------------------------------------------
    def stop(self, *_args) -> None:
        log.warning("Stop requested")
        self._stop = True

    def step(self) -> None:
        eng = self.engine
        assert eng is not None
        now = self.now()
        self._update_quotes()
        for sym, bar in self._new_bars(now):
            eng.on_bar(sym, bar)
            self.last_ts[sym] = bar.ts
            self.prices.setdefault(sym, bar.close)
        eng.heartbeat(now, dict(self.prices))
        mono = self.mono()
        if mono - self._last_reconcile >= 30:
            self._last_reconcile = mono
            self._reconcile_balance()
            self._save()
        if mono - self._last_status >= 60:
            self._last_status = mono
            self._status_line()

    def _reconcile_balance(self) -> None:
        """When flat, trust Vest's account value over the bot's own bookkeeping."""
        eng = self.engine
        if self.mode != "live" or eng is None or eng.open_count() > 0 or self.account_cache is None:
            return
        try:
            acct = self.account_cache.get(0)
        except (VestError, requests.RequestException):
            return
        api = account_equity(acct)
        t = eng.risk.t
        if abs(api - t.balance) >= 0.5:
            log.info("Balance reconciled with Vest: %.2f -> %.2f (funding, fees or rounding)", t.balance, api)
            prev = t.status
            t.adjust_balance(api)
            if t.status != prev:
                log.warning("[PROP] %s", t.s.status_reason)

    def _status_line(self) -> None:
        eng = self.engine
        assert eng is not None
        t = eng.risk.t
        parts = []
        for sym, b in eng.brokers.items():
            p = b.position
            if p is not None:
                m = self.markets[sym]
                px = self.prices.get(sym, p.entry_price)
                parts.append(f"{sym} {p.side.name} {m.fmt_size(p.size)} @ {m.fmt_price(p.entry_price)} "
                             f"stop {m.fmt_price(p.stop_price)} uPnL {p.unrealized(px):+.2f}")
        floor_room = t.balance - t.equity_floor
        dll_room = t.balance - t.daily_floor()
        log.info("Status | %s | balance %.2f | day %+.2f | to target %s | floor room %s | daily room %s | %s",
                 t.status.upper(), t.balance, t.day_pnl(),
                 f"{t.required_total_profit() - t.total_profit:.2f}" if t.enabled and t.target else "-",
                 f"{floor_room:.2f}" if floor_room < 1e300 else "-",
                 f"{dll_room:.2f}" if dll_room < 1e300 else "-",
                 "; ".join(parts) or "flat")

    def run(self) -> None:
        self.setup()
        self.warmup()
        self.seed_today()
        if self.feed is not None:
            self.feed.start()
        signal.signal(signal.SIGINT, self.stop)
        try:
            signal.signal(signal.SIGTERM, self.stop)
        except (AttributeError, ValueError):
            pass
        log.info("Bot running (%s) on %s. Ctrl+C to stop.", self.mode.upper(), ", ".join(self.symbols))
        errors = 0
        while not self._stop:
            try:
                self.step()
                errors = 0
            except (VestError, requests.RequestException) as exc:
                errors += 1
                log.error("API error (%d in a row): %s", errors, exc)
                if errors >= 15:
                    log.critical("Too many consecutive API errors; stopping the bot.")
                    break
            except Exception:
                log.exception("Unexpected error in the main loop")
                errors += 1
                if errors >= 5:
                    break
            for _ in range(max(int(self.poll * 10), 1)):
                if self._stop:
                    break
                self.sleep(0.1)
        self.shutdown()

    def shutdown(self) -> None:
        eng = self.engine
        if eng is not None and eng.open_count() > 0:
            if self.flatten_on_exit:
                log.warning("Flattening open positions before exit")
                try:
                    eng.flatten_all("bot shutdown", self.now(), dict(self.prices))
                except Exception:
                    log.exception("Flatten on exit failed. CHECK YOUR VEST ACCOUNT MANUALLY.")
            else:
                log.warning("Exiting with open positions; their stop-loss and take-profit orders stay on Vest.")
        if self.feed is not None:
            self.feed.stop()
        self._save()
        log.info("Bot stopped.")
