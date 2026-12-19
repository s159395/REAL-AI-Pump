"""Bollinger-band mean-reversion scalp, for ranging markets only.

Long setup (shorts are the mirror image):
  * regime: the trend EMA is flat (its slope per bar is under
    ``max_trend_slope_atr`` x ATR), so the market is ranging, not trending;
  * the previous bar pierced the lower band with RSI oversold;
  * trigger: this bar closes back inside the band and green.
Stop goes beyond the extreme of the two bars (plus an ATR buffer). Target is
the middle band, accepted only if it pays at least ``min_target_r`` and capped
at ``max_target_r``.
"""

from __future__ import annotations

from typing import Optional

from ..indicators import ATR, EMA, RSI, Bollinger, RollingWindow
from ..models import Bar, Side, Signal
from .base import Strategy, StrategyContext


class BollingerReversion(Strategy):
    name = "bb_reversion"

    def __init__(self, params, market, clock):
        super().__init__(params, market, clock)
        p = self.p
        self.bb = Bollinger(int(p.get("bb_period", 20)), float(p.get("bb_std", 2.2)))
        self.rsi = RSI(int(p.get("rsi_period", 7)))
        self.atr = ATR(int(p.get("atr_period", 14)))
        self.trend = EMA(int(p.get("trend_ema", 50)))
        self.slope_n = int(p.get("slope_lookback", 5))
        self.trend_hist = RollingWindow(self.slope_n + 1)
        self.max_slope_atr = float(p.get("max_trend_slope_atr", 0.15))
        self.oversold = float(p.get("rsi_oversold", 25.0))
        self.overbought = float(p.get("rsi_overbought", 75.0))
        self.buffer_atr = float(p.get("stop_buffer_atr", 0.3))
        self.min_target_r = float(p.get("min_target_r", 1.0))
        self.max_target_r = float(p.get("max_target_r", 2.5))
        # previous bar and the band/RSI values at its close
        self.prev: Optional[Bar] = None
        self.prev_lower = self.prev_upper = None
        self.prev_rsi: Optional[float] = None
        self._last: Optional[Bar] = None
        self._last_lower = self._last_upper = None
        self._last_rsi: Optional[float] = None

    def update(self, bar: Bar) -> None:
        # Shift "last" into "prev" before updating, so evaluate() sees the bar before this one.
        self.prev, self.prev_lower, self.prev_upper, self.prev_rsi = (
            self._last, self._last_lower, self._last_upper, self._last_rsi)
        self.bb.update(bar.close)
        self.rsi.update(bar.close)
        self.atr.update(bar)
        self.trend.update(bar.close)
        if self.trend.ready:
            self.trend_hist.append(self.trend.value)
        self._last = bar
        if self.bb.ready:
            self._last_lower, self._last_upper = self.bb.lower, self.bb.upper
        self._last_rsi = self.rsi.value

    def evaluate(self, bar: Bar, ctx: StrategyContext) -> Optional[Signal]:
        if not (self.bb.ready and self.atr.ready and self.rsi.ready and self.trend_hist.full):
            return None
        if self.prev is None or self.prev_lower is None or self.prev_rsi is None:
            return None
        atr = self.atr.value
        if not atr or atr <= 0:
            return None
        slope_per_bar = abs(self.trend_hist[-1] - self.trend_hist[0]) / self.slope_n
        if slope_per_bar > self.max_slope_atr * atr:
            return None  # trending: don't fade it
        mid = self.bb.mid
        p = self.prev

        # ---- long: previous bar pierced the lower band while oversold, this bar closes back inside ----
        if p.low < self.prev_lower and self.prev_rsi <= self.oversold:
            if bar.close > self.bb.lower and bar.close > bar.open and bar.close < mid:
                stop = min(p.low, bar.low) - self.buffer_atr * atr
                risk = bar.close - stop
                reward = mid - bar.close
                if risk > 0 and self.stop_ok(bar.close, stop) and reward >= self.min_target_r * risk:
                    target = bar.close + min(reward, self.max_target_r * risk)
                    return self.make_signal(Side.LONG, bar.close, stop, target,
                                            f"lower-band rejection, RSI {self.prev_rsi:.0f}", ctx)

        # ---- short ----
        if p.high > self.prev_upper and self.prev_rsi >= self.overbought:
            if bar.close < self.bb.upper and bar.close < bar.open and bar.close > mid:
                stop = max(p.high, bar.high) + self.buffer_atr * atr
                risk = stop - bar.close
                reward = bar.close - mid
                if risk > 0 and self.stop_ok(bar.close, stop) and reward >= self.min_target_r * risk:
                    target = bar.close - min(reward, self.max_target_r * risk)
                    return self.make_signal(Side.SHORT, bar.close, stop, target,
                                            f"upper-band rejection, RSI {self.prev_rsi:.0f}", ctx)
        return None
