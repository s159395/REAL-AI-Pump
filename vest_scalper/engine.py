"""The trading engine: one loop shared by backtest, paper and live trading.

It trades several markets at once with one shared risk manager, so the prop
account's daily loss limit and drawdown floor are respected across all of
them. Feed it completed 1-minute bars per symbol in time order. On each bar it:
  1. rolls the trading day at the prop firm's daily reset,
  2. lets that market's broker process fills (stops/targets),
  3. marks every open position to market and checks the account limits,
  4. forces exits (news flatten, risk kill-switch, time stop),
  5. moves the stop to break-even (after fees) once the trade is +1R,
  6. builds each strategy's N-minute bars and asks for signals,
  7. sizes and submits a bracketed entry if every risk gate allows it.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Callable, Optional

from .broker.base import Broker
from .models import Bar, Bracket, Market, Side, Signal, TradeRecord
from .risk import RiskManager
from .sessions import Clock
from .strategies.base import Strategy, StrategyContext

log = logging.getLogger("vest_scalper.engine")

ONE_MIN = timedelta(minutes=1)


class BarAggregator:
    """Builds N-minute bars from 1-minute bars, aligned to UTC (e.g. :00, :03, :06 for 3m)."""

    def __init__(self, minutes: int):
        self.n = int(minutes)
        self._bucket: Optional[datetime] = None
        self._o = self._h = self._l = self._c = 0.0
        self._v = 0.0

    def _bucket_start(self, ts: datetime) -> datetime:
        epoch_min = int(ts.timestamp() // 60)
        start = epoch_min - (epoch_min % self.n)
        return ts - timedelta(minutes=epoch_min - start, seconds=ts.second, microseconds=ts.microsecond)

    def _emit(self) -> Bar:
        assert self._bucket is not None
        bar = Bar(self._bucket, self._o, self._h, self._l, self._c, self._v)
        self._bucket = None
        return bar

    def add(self, bar: Bar) -> list[Bar]:
        if self.n <= 1:
            return [bar]
        out: list[Bar] = []
        b = self._bucket_start(bar.ts)
        if self._bucket is not None and b != self._bucket:
            out.append(self._emit())  # the previous bucket ended with a gap
        if self._bucket is None:
            self._bucket = b
            self._o, self._h, self._l, self._c, self._v = bar.open, bar.high, bar.low, bar.close, bar.volume
        else:
            self._h = max(self._h, bar.high)
            self._l = min(self._l, bar.low)
            self._c = bar.close
            self._v += bar.volume
        if bar.ts + ONE_MIN >= self._bucket + timedelta(minutes=self.n):
            out.append(self._emit())
        return out


@dataclass
class EngineEvent:
    ts: datetime
    kind: str
    message: str
    symbol: str = ""


@dataclass
class DaySummary:
    day: date
    pnl: float
    trades: int
    end_balance: float


class TradingEngine:
    def __init__(
        self,
        cfg: dict,
        markets: dict[str, Market],
        clock: Clock,
        strategies: dict[str, list[Strategy]],
        risk: RiskManager,
        brokers: dict[str, Broker],
        on_trade: Optional[Callable[[TradeRecord], None]] = None,
        on_event: Optional[Callable[[EngineEvent], None]] = None,
    ):
        self.cfg = cfg
        self.markets = markets
        self.clock = clock
        self.strategies = strategies
        self.risk = risk
        self.brokers = brokers
        self.on_trade = on_trade
        self.on_event = on_event
        mg = cfg.get("management", {})
        self.be_r = float(mg.get("breakeven_at_r", 0) or 0)
        self.be_cover_fees = bool(mg.get("breakeven_cover_fees", True))
        self.be_offset = float(mg.get("breakeven_offset_bps", 0) or 0) / 1e4
        self.time_stop = float(mg.get("time_stop_minutes", 0) or 0)
        self.flatten_at_reset = bool(mg.get("flatten_at_day_reset", False))
        self.aggs = {(sym, s.name): BarAggregator(s.timeframe) for sym, ss in strategies.items() for s in ss}
        self.entries_today: dict[tuple[str, str], int] = defaultdict(int)
        self.current_day: Optional[date] = None
        self.trading_enabled = True
        self.trades: list[TradeRecord] = []
        self.days: list[DaySummary] = []
        self.events: list[EngineEvent] = []
        self.last_price: dict[str, float] = {}
        self.spread_bps: dict[str, float] = {}  # live/paper: set by the runner from the order book
        self._day_trades = 0
        self.last_ts: Optional[datetime] = None

    # ---- bookkeeping ---------------------------------------------------
    def _event(self, ts: datetime, kind: str, msg: str, symbol: str = "") -> None:
        ev = EngineEvent(ts, kind, msg, symbol)
        self.events.append(ev)
        if len(self.events) > 5000:
            del self.events[:1000]
        if self.on_event:
            self.on_event(ev)

    def _record(self, trade: TradeRecord) -> None:
        trade.trading_day = self.current_day
        self.trades.append(trade)
        self._day_trades += 1
        prev = self.risk.t.status
        self.risk.on_trade_closed(trade)
        if self.risk.t.status != prev:
            self._event(trade.exit_time, "prop", self.risk.t.s.status_reason)
        m = self.markets[trade.symbol]
        self._event(
            trade.exit_time, "exit",
            f"{trade.symbol} {trade.strategy} {trade.side.name} {m.fmt_size(trade.size)} closed by "
            f"{trade.exit_reason}: {m.fmt_price(trade.entry_price)} -> {m.fmt_price(trade.exit_price)}, "
            f"net {trade.net_pnl:+.2f} (fees {trade.fees:.2f}, {trade.r_multiple:+.2f}R) | "
            f"balance {self.risk.t.balance:.2f}",
            trade.symbol,
        )
        if self.on_trade:
            self.on_trade(trade)

    def _record_all(self, trades: list[TradeRecord]) -> None:
        for tr in trades:
            self._record(tr)

    # ---- account views ---------------------------------------------------
    def open_count(self) -> int:
        return sum(0 if b.is_flat else 1 for b in self.brokers.values())

    def unrealized(self, prices: Optional[dict[str, float]] = None) -> float:
        total = 0.0
        for sym, b in self.brokers.items():
            pos = b.position
            if pos is None:
                continue
            px = (prices or {}).get(sym) or self.last_price.get(sym) or pos.entry_price
            total += pos.unrealized(px)
        return total

    def equity(self) -> float:
        return self.risk.t.balance + self.unrealized()

    def open_notional(self) -> float:
        return sum(b.position.notional for b in self.brokers.values() if b.position is not None)

    def open_risk(self) -> float:
        """$ still at risk on open positions if every stop fills (plus exit costs)."""
        total = 0.0
        for sym, b in self.brokers.items():
            pos = b.position
            if pos is None:
                continue
            to_stop = max(0.0, (pos.entry_price - pos.stop_price) * pos.side.sign) * pos.size
            total += to_stop + self.risk.cost_per_unit(pos.entry_price, self.markets[sym]) * pos.size / 2
        return total

    # ---- day handling ----------------------------------------------------
    def _close_day(self) -> None:
        if self.current_day is not None:
            t = self.risk.t
            self.days.append(DaySummary(self.current_day, t.day_pnl(), self._day_trades, t.balance))

    def _maybe_roll_day(self, ts: datetime) -> None:
        day = self.clock.trading_day(ts)
        if self.current_day is not None and day <= self.current_day:
            return
        if self.current_day is not None and self.flatten_at_reset:
            self.flatten_all("day reset", ts)
        self._close_day()
        prev = self.risk.t.status
        self.risk.start_day(day, self.equity())
        self.current_day = day
        self.entries_today = defaultdict(int)
        self._day_trades = 0
        if self.risk.t.status != prev:
            self._event(ts, "prop", self.risk.t.s.status_reason)

    def flatten_all(self, reason: str, now: datetime, prices: Optional[dict[str, float]] = None) -> None:
        for sym, b in self.brokers.items():
            if b.position is None and b.is_flat:
                continue
            px = (prices or {}).get(sym) or self.last_price.get(sym)
            if px is None and b.position is not None:
                px = b.position.entry_price
            self._record_all(b.flatten(reason, px or 0.0, now))

    def finish(self) -> None:
        """Call after the last bar so open trades and the final day are closed out."""
        if self.last_ts is not None:
            self.flatten_all("end of data", self.last_ts + ONE_MIN)
        self._close_day()
        self.risk.t.end_day()
        self.current_day = None

    # ---- warmup (live start-up) -------------------------------------------
    def warmup(self, symbol: str, bars: list[Bar]) -> None:
        """Feed history to one market's strategies only (no orders, no risk changes)."""
        for bar in bars:
            for strat in self.strategies.get(symbol, []):
                for htf in self.aggs[(symbol, strat.name)].add(bar):
                    ctx = StrategyContext(
                        now=htf.ts + timedelta(minutes=strat.timeframe),
                        trading_day=self.clock.trading_day(htf.ts),
                        flat=False,
                        entries_today=0,
                    )
                    strat.on_bar(htf, ctx)
            self.last_price[symbol] = bar.close

    # ---- main step -------------------------------------------------------
    def on_bar(self, symbol: str, bar: Bar) -> None:
        now = bar.ts + ONE_MIN
        self._maybe_roll_day(bar.ts)
        self.last_ts = bar.ts if self.last_ts is None else max(self.last_ts, bar.ts)
        broker = self.brokers[symbol]
        self._record_all(broker.process_bar(bar))
        self.last_price[symbol] = bar.close
        self._mark(symbol, bar, now)
        self._manage(symbol, bar, now)
        self._run_strategies(symbol, bar, now)

    def heartbeat(self, now: datetime, prices: Optional[dict[str, float]] = None) -> None:
        """Between-bar checks for live trading: exchange sync and emergency exits."""
        for b in self.brokers.values():
            self._record_all(b.heartbeat(now))
        for sym, px in (prices or {}).items():
            if px:
                self.last_price[sym] = px
        if self.open_count() == 0:
            return
        reason = self._account_exit_reason(now, self.unrealized(prices))
        if reason:
            self._event(now, "flatten", reason)
            self.flatten_all(reason, now, prices)
            return
        for sym, b in self.brokers.items():
            pos = b.position
            if pos is not None and self.time_stop and now - pos.entry_time >= timedelta(minutes=self.time_stop):
                self._event(now, "flatten", f"{sym} time stop", sym)
                self._record_all(b.flatten("time stop", self.last_price.get(sym, pos.entry_price), now))

    def _account_exit_reason(self, now: datetime, unrealized: float) -> Optional[str]:
        nb = self.clock.must_flatten_for_news(now)
        if nb is not None:
            return f"news flatten {nb.label}".strip()
        return self.risk.must_flatten(unrealized)

    def _mark(self, symbol: str, bar: Bar, now: datetime) -> None:
        if self.open_count() == 0:
            return
        worst = best = 0.0
        for sym, b in self.brokers.items():
            pos = b.position
            if pos is None:
                continue
            if sym == symbol:
                lo, hi = (bar.low, bar.high) if pos.side is Side.LONG else (bar.high, bar.low)
                worst += pos.unrealized(lo)
                best += pos.unrealized(hi)
            else:
                u = pos.unrealized(self.last_price.get(sym, pos.entry_price))
                worst += u
                best += u
        prev = self.risk.t.status
        self.risk.t.mark(worst, best)
        if self.risk.t.status != prev:
            self._event(now, "prop", self.risk.t.s.status_reason)

    def _manage(self, symbol: str, bar: Bar, now: datetime) -> None:
        if self.open_count() == 0:
            return
        reason = self._account_exit_reason(now, self.unrealized())
        if reason:
            self._event(now, "flatten", reason)
            self.flatten_all(reason, now)
            return
        broker = self.brokers[symbol]
        pos = broker.position
        if pos is None:
            return
        if self.time_stop and now - pos.entry_time >= timedelta(minutes=self.time_stop):
            self._event(now, "flatten", f"{symbol} time stop", symbol)
            self._record_all(broker.flatten("time stop", bar.close, now))
            return
        # Break-even stop once the trade has gone be_r x its initial risk our way.
        if self.be_r > 0 and not pos.moved_to_breakeven and pos.initial_risk_per_unit > 0:
            m = self.markets[symbol]
            fav = (bar.high - pos.entry_price) if pos.side is Side.LONG else (pos.entry_price - bar.low)
            if fav >= self.be_r * pos.initial_risk_per_unit:
                offset = pos.entry_price * self.be_offset
                if self.be_cover_fees:
                    offset += self.risk.cost_per_unit(pos.entry_price, m)
                new_stop = m.round_price(pos.entry_price + pos.side.sign * offset)
                valid = (new_stop < bar.close - m.tick) if pos.side is Side.LONG else (new_stop > bar.close + m.tick)
                improves = new_stop > pos.stop_price if pos.side is Side.LONG else new_stop < pos.stop_price
                if valid and improves and broker.modify_stop(new_stop):
                    pos.moved_to_breakeven = True
                    self._event(now, "manage", f"{symbol} stop moved to break-even {m.fmt_price(new_stop)}", symbol)

    def _run_strategies(self, symbol: str, bar: Bar, now: datetime) -> None:
        broker = self.brokers[symbol]
        signals: list[Signal] = []
        for strat in self.strategies.get(symbol, []):
            for htf in self.aggs[(symbol, strat.name)].add(bar):
                ctx = StrategyContext(
                    now=now,
                    trading_day=self.clock.trading_day(htf.ts),
                    flat=broker.is_flat,
                    entries_today=self.entries_today[(symbol, strat.name)],
                )
                sig = strat.on_bar(htf, ctx)
                if sig is not None:
                    signals.append(sig)
        if signals:
            self._try_enter(signals[0], now)  # strategies are listed in priority order

    def _try_enter(self, sig: Signal, now: datetime) -> None:
        sym = sig.symbol
        broker = self.brokers[sym]
        m = self.markets[sym]
        if not self.trading_enabled or not broker.is_flat:
            return

        def skip(why: str) -> None:
            self._event(now, "skip", f"{sym} {sig.strategy} {sig.side.name} skipped: {why}", sym)

        ok, why = self.clock.can_enter(now)
        if ok:
            ok, why = self.risk.can_open(now, self.open_count())
        if not ok:
            return skip(why)
        spread = self.spread_bps.get(sym)
        if spread is not None and self.risk.max_spread_bps and spread > self.risk.max_spread_bps:
            return skip(f"spread {spread:.1f} bps > {self.risk.max_spread_bps:g}")
        ok, why = self.risk.reward_covers_costs(sig, m)
        if not ok:
            return skip(why)
        size, risk_dollars, why = self.risk.size_for(
            sig, m, equity=self.equity(), open_notional=self.open_notional(), open_risk=self.open_risk())
        if size <= 0:
            return skip(why)
        bracket = Bracket(stop_dist=abs(sig.entry_ref - sig.stop), target_dist=abs(sig.target - sig.entry_ref))
        if bracket.stop_dist < m.tick or bracket.target_dist < m.tick:
            return skip("bracket narrower than one tick")
        if broker.submit_entry(sig, size, bracket, now, risk_dollars):
            self.entries_today[(sym, sig.strategy)] += 1
            self.risk.on_entry()
            self._event(
                now, "entry",
                f"{sym} {sig.strategy} {sig.side.name} {m.fmt_size(size)} @~{m.fmt_price(sig.entry_ref)} "
                f"stop {m.fmt_price(sig.stop)} target {m.fmt_price(sig.target)} "
                f"(notional ${size * sig.entry_ref:,.0f}, risk ~${risk_dollars:.2f}) | {sig.reason}",
                sym,
            )
        else:
            self._event(now, "error", f"broker rejected entry for {sym} {sig.strategy}", sym)
