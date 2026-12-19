"""Trend micro-pullback scalp.

Long setup (shorts are the mirror image):
  * trend: fast EMA above slow EMA, slow EMA rising over ``slope_lookback`` bars,
    price above the day's VWAP but not stretched far from it;
  * pullback: the bar's low reaches within ``touch_atr`` x ATR of the fast EMA;
  * trigger: the bar closes back above the fast EMA, green, RSI not overbought.
Stop goes beyond the recent swing low (plus an ATR buffer); target = ``target_r`` x risk.
"""

from __future__ import annotations

from datetime import date
from typing import Optional

from ..indicators import ATR, EMA, RSI, DayVWAP, RollingWindow
from ..models import Bar, Side, Signal
from .base import Strategy, StrategyContext


class EmaPullback(Strategy):
    name = "ema_pullback"

    def __init__(self, params, market, clock):
        super().__init__(params, market, clock)
        p = self.p
        self.fast = EMA(int(p.get("fast_ema", 8)))
        self.slow = EMA(int(p.get("slow_ema", 21)))
        self.atr = ATR(int(p.get("atr_period", 14)))
        self.rsi = RSI(int(p.get("rsi_period", 7)))
        self.vwap = DayVWAP()
        self.slope_n = int(p.get("slope_lookback", 3))
        self.slow_hist = RollingWindow(self.slope_n + 1)
        self.swing_n = int(p.get("swing_lookback", 3))
        self.bars = RollingWindow(max(self.swing_n, 1))
        self.touch_atr = float(p.get("touch_atr", 0.3))
        self.buffer_atr = float(p.get("stop_buffer_atr", 0.2))
        self.min_stop_atr = float(p.get("min_stop_atr", 0.6))
        self.max_stop_atr = float(p.get("max_stop_atr", 2.5))
        self.target_r = float(p.get("target_r", 1.5))
        self.rsi_long_max = float(p.get("rsi_long_max", 70.0))
        self.rsi_short_min = float(p.get("rsi_short_min", 30.0))
        self.vwap_filter = bool(p.get("vwap_filter", True))
        self.max_vwap_atr = float(p.get("max_vwap_distance_atr", 3.0))

    def on_new_day(self, day: date) -> None:
        self.vwap.reset()

    def update(self, bar: Bar) -> None:
        self.fast.update(bar.close)
        self.slow.update(bar.close)
        self.atr.update(bar)
        self.rsi.update(bar.close)
        self.vwap.update(bar)
        if self.slow.ready:
            self.slow_hist.append(self.slow.value)
        self.bars.append(bar)

    def evaluate(self, bar: Bar, ctx: StrategyContext) -> Optional[Signal]:
        if not (self.fast.ready and self.slow.ready and self.atr.ready and self.rsi.ready):
            return None
        if not self.slow_hist.full or not self.bars.full:
            return None
        atr = self.atr.value
        if not atr or atr <= 0:
            return None
        fast, slow, rsi, vwap = self.fast.value, self.slow.value, self.rsi.value, self.vwap.value
        slope = self.slow_hist[-1] - self.slow_hist[0]
        recent = self.bars.values()

        # ---- long ----
        if fast > slow and slope > 0:
            vwap_ok = not self.vwap_filter or (bar.close > vwap and (bar.close - vwap) <= self.max_vwap_atr * atr)
            touched = bar.low <= fast + self.touch_atr * atr
            trigger = bar.close > fast and bar.close > bar.open and rsi <= self.rsi_long_max
            if vwap_ok and touched and trigger:
                swing = min(b.low for b in recent)
                stop = swing - self.buffer_atr * atr
                risk = bar.close - stop
                if self.min_stop_atr * atr <= risk <= self.max_stop_atr * atr and self.stop_ok(bar.close, stop):
                    target = bar.close + self.target_r * risk
                    return self.make_signal(Side.LONG, bar.close, stop, target,
                                            f"pullback to EMA{self.fast.period} in uptrend, RSI {rsi:.0f}", ctx)

        # ---- short ----
        if fast < slow and slope < 0:
            vwap_ok = not self.vwap_filter or (bar.close < vwap and (vwap - bar.close) <= self.max_vwap_atr * atr)
            touched = bar.high >= fast - self.touch_atr * atr
            trigger = bar.close < fast and bar.close < bar.open and rsi >= self.rsi_short_min
            if vwap_ok and touched and trigger:
                swing = max(b.high for b in recent)
                stop = swing + self.buffer_atr * atr
                risk = stop - bar.close
                if self.min_stop_atr * atr <= risk <= self.max_stop_atr * atr and self.stop_ok(bar.close, stop):
                    target = bar.close - self.target_r * risk
                    return self.make_signal(Side.SHORT, bar.close, stop, target,
                                            f"pullback to EMA{self.fast.period} in downtrend, RSI {rsi:.0f}", ctx)
        return None
