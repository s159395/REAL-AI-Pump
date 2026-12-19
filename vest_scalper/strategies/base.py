"""Strategy interface."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Optional

from ..models import Bar, Market, Side, Signal
from ..sessions import Clock


@dataclass
class StrategyContext:
    """What the engine tells a strategy when it evaluates a bar."""

    now: datetime  # bar close time
    trading_day: date
    flat: bool  # True if this symbol has no open position or pending entry
    entries_today: int  # entries this strategy has taken today on this symbol


class Strategy:
    name = "base"

    def __init__(self, params: dict, market: Market, clock: Clock):
        self.p = dict(params or {})
        self.market = market
        self.clock = clock
        self.timeframe = int(self.p.get("timeframe", 3))
        self.max_entries = int(self.p.get("max_entries", 6))
        self.cooldown_bars = int(self.p.get("cooldown_bars", 0))
        self.min_stop_bps = float(self.p.get("min_stop_bps", 10.0))
        self.max_stop_bps = float(self.p.get("max_stop_bps", 200.0))
        self.current_day: Optional[date] = None
        self._bars_since_signal = 10**9

    def on_bar(self, bar: Bar, ctx: StrategyContext) -> Optional[Signal]:
        """Called on every completed bar of ``self.timeframe`` minutes."""
        if ctx.trading_day != self.current_day:
            self.current_day = ctx.trading_day
            self.on_new_day(ctx.trading_day)
        self._bars_since_signal += 1
        self.update(bar)
        if not ctx.flat or ctx.entries_today >= self.max_entries:
            return None
        if self._bars_since_signal <= self.cooldown_bars:
            return None
        sig = self.evaluate(bar, ctx)
        if sig is not None:
            self._bars_since_signal = 0
        return sig

    def on_new_day(self, day: date) -> None:
        pass

    def update(self, bar: Bar) -> None:
        """Update indicators. Runs on every bar, even when no signal is possible."""
        raise NotImplementedError

    def evaluate(self, bar: Bar, ctx: StrategyContext) -> Optional[Signal]:
        raise NotImplementedError

    # ---- helpers -----------------------------------------------------
    def stop_ok(self, entry: float, stop: float) -> bool:
        if entry <= 0:
            return False
        bps = abs(entry - stop) / entry * 1e4
        return self.min_stop_bps <= bps <= self.max_stop_bps

    def make_signal(self, side: Side, entry: float, stop: float, target: float, reason: str,
                    ctx: StrategyContext) -> Signal:
        m = self.market
        return Signal(
            symbol=m.symbol,
            side=side,
            entry_ref=entry,
            stop=m.round_price(stop),
            target=m.round_price(target),
            strategy=self.name,
            reason=reason,
            ts=ctx.now,
        )
