"""Volatility-squeeze breakout scalp.

  * squeeze: Bollinger band width has been in the lowest ``squeeze_percentile``
    of the last ``squeeze_lookback`` bars for at least ``min_squeeze_bars`` bars;
  * trigger: a bar closes beyond the high (low) of the previous
    ``breakout_lookback`` bars on volume above ``volume_mult`` x average, in the
    direction of the trend EMA (if ``trend_filter``).
Stop: the tighter of the range midpoint and ``stop_atr`` x ATR. Target = ``target_r`` x risk.
"""

from __future__ import annotations

from typing import Optional

from ..indicators import ATR, EMA, Bollinger, RollingWindow
from ..models import Bar, Side, Signal
from .base import Strategy, StrategyContext


class SqueezeBreakout(Strategy):
    name = "squeeze_breakout"

    def __init__(self, params, market, clock):
        super().__init__(params, market, clock)
        p = self.p
        self.bb = Bollinger(int(p.get("bb_period", 20)), float(p.get("bb_std", 2.0)))
        self.atr = ATR(int(p.get("atr_period", 14)))
        self.trend = EMA(int(p.get("trend_ema", 50)))
        self.trend_filter = bool(p.get("trend_filter", True))
        self.widths = RollingWindow(int(p.get("squeeze_lookback", 120)))
        self.pct = float(p.get("squeeze_percentile", 0.15))
        self.min_squeeze = int(p.get("min_squeeze_bars", 3))
        self.n = int(p.get("breakout_lookback", 12))
        self.range_bars = RollingWindow(self.n + 1)  # previous n bars + this one
        self.vols = RollingWindow(20)
        self.vol_mult = float(p.get("volume_mult", 1.5))
        self.stop_atr = float(p.get("stop_atr", 1.2))
        self.target_r = float(p.get("target_r", 2.0))
        self.squeeze_run = 0  # consecutive squeezed bars, ending at the previous bar
        self._squeezed_now = False

    def update(self, bar: Bar) -> None:
        self.squeeze_run = self.squeeze_run + 1 if self._squeezed_now else 0
        self.bb.update(bar.close)
        self.atr.update(bar)
        self.trend.update(bar.close)
        self._squeezed_now = False
        if self.bb.ready:
            w = self.bb.width
            if self.widths.full:
                ranked = sorted(self.widths.values())
                cutoff = ranked[max(int(len(ranked) * self.pct) - 1, 0)]
                self._squeezed_now = w <= cutoff
            self.widths.append(w)
        self.range_bars.append(bar)
        self.vols.append(bar.volume)

    def evaluate(self, bar: Bar, ctx: StrategyContext) -> Optional[Signal]:
        if not (self.atr.ready and self.trend.ready and self.range_bars.full and self.widths.full):
            return None
        if self.squeeze_run < self.min_squeeze:
            return None
        atr = self.atr.value
        if not atr or atr <= 0:
            return None
        prior = self.range_bars.values()[:-1]
        hi, lo = max(b.high for b in prior), min(b.low for b in prior)
        mid = (hi + lo) / 2
        vols = [v for v in self.vols.values()[:-1] if v > 0]
        if vols and bar.volume > 0:
            if bar.volume < self.vol_mult * (sum(vols) / len(vols)):
                return None
        trend = self.trend.value

        if bar.close > hi and (not self.trend_filter or bar.close > trend):
            stop = max(mid, bar.close - self.stop_atr * atr)
            if self.stop_ok(bar.close, stop):
                risk = bar.close - stop
                return self.make_signal(Side.LONG, bar.close, stop, bar.close + self.target_r * risk,
                                        f"squeeze breakout above {hi:.{self.market.price_decimals}f}", ctx)
        if bar.close < lo and (not self.trend_filter or bar.close < trend):
            stop = min(mid, bar.close + self.stop_atr * atr)
            if self.stop_ok(bar.close, stop):
                risk = stop - bar.close
                return self.make_signal(Side.SHORT, bar.close, stop, bar.close - self.target_r * risk,
                                        f"squeeze breakdown below {lo:.{self.market.price_decimals}f}", ctx)
        return None
