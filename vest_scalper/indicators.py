"""Streaming indicators, updated one bar at a time.

The same objects run in backtests and in live trading, so a strategy sees
identical values in both.
"""

from __future__ import annotations

import math
from collections import deque
from typing import Optional

from .models import Bar


class EMA:
    def __init__(self, period: int):
        if period < 1:
            raise ValueError("EMA period must be >= 1")
        self.period = period
        self.alpha = 2.0 / (period + 1)
        self.value: Optional[float] = None
        self._seed: list[float] = []

    def update(self, x: float) -> Optional[float]:
        if self.value is None:
            self._seed.append(x)
            if len(self._seed) >= self.period:
                self.value = sum(self._seed) / len(self._seed)
                self._seed = []
            return self.value
        self.value = self.alpha * x + (1 - self.alpha) * self.value
        return self.value

    @property
    def ready(self) -> bool:
        return self.value is not None


class ATR:
    """Wilder's Average True Range."""

    def __init__(self, period: int = 14):
        self.period = period
        self.value: Optional[float] = None
        self._prev_close: Optional[float] = None
        self._seed: list[float] = []

    def update(self, bar: Bar) -> Optional[float]:
        if self._prev_close is None:
            tr = bar.high - bar.low
        else:
            tr = max(bar.high - bar.low, abs(bar.high - self._prev_close), abs(bar.low - self._prev_close))
        self._prev_close = bar.close
        if self.value is None:
            self._seed.append(tr)
            if len(self._seed) >= self.period:
                self.value = sum(self._seed) / len(self._seed)
                self._seed = []
            return self.value
        self.value = (self.value * (self.period - 1) + tr) / self.period
        return self.value

    @property
    def ready(self) -> bool:
        return self.value is not None


class RSI:
    """Wilder's Relative Strength Index."""

    def __init__(self, period: int = 14):
        self.period = period
        self.value: Optional[float] = None
        self._prev: Optional[float] = None
        self._gains: list[float] = []
        self._losses: list[float] = []
        self._avg_gain: Optional[float] = None
        self._avg_loss: Optional[float] = None

    def update(self, x: float) -> Optional[float]:
        if self._prev is None:
            self._prev = x
            return None
        change = x - self._prev
        self._prev = x
        gain, loss = max(change, 0.0), max(-change, 0.0)
        if self._avg_gain is None:
            self._gains.append(gain)
            self._losses.append(loss)
            if len(self._gains) < self.period:
                return None
            self._avg_gain = sum(self._gains) / self.period
            self._avg_loss = sum(self._losses) / self.period
        else:
            self._avg_gain = (self._avg_gain * (self.period - 1) + gain) / self.period
            self._avg_loss = (self._avg_loss * (self.period - 1) + loss) / self.period
        if self._avg_loss == 0:
            self.value = 100.0 if self._avg_gain > 0 else 50.0
        else:
            rs = self._avg_gain / self._avg_loss
            self.value = 100.0 - 100.0 / (1.0 + rs)
        return self.value

    @property
    def ready(self) -> bool:
        return self.value is not None


class Bollinger:
    """Rolling mean and population standard deviation over ``period`` closes."""

    def __init__(self, period: int = 20, num_std: float = 2.0):
        self.period = period
        self.k = num_std
        self._w: deque = deque(maxlen=period)
        self.mid: Optional[float] = None
        self.std: Optional[float] = None

    def update(self, x: float) -> Optional[float]:
        self._w.append(x)
        if len(self._w) < self.period:
            return None
        m = sum(self._w) / self.period
        var = sum((v - m) ** 2 for v in self._w) / self.period
        self.mid, self.std = m, math.sqrt(max(var, 0.0))
        return self.mid

    @property
    def ready(self) -> bool:
        return self.mid is not None

    @property
    def upper(self) -> float:
        assert self.mid is not None and self.std is not None
        return self.mid + self.k * self.std

    @property
    def lower(self) -> float:
        assert self.mid is not None and self.std is not None
        return self.mid - self.k * self.std

    @property
    def width(self) -> float:
        """Band width as a fraction of the mid price."""
        assert self.mid is not None and self.std is not None
        return 2 * self.k * self.std / self.mid if self.mid else 0.0


class DayVWAP:
    """Volume-weighted average price that the caller resets at each day boundary."""

    def __init__(self):
        self.reset()

    def reset(self) -> None:
        self._pv = 0.0
        self._v = 0.0
        self.value: Optional[float] = None

    def update(self, bar: Bar) -> Optional[float]:
        typical = (bar.high + bar.low + bar.close) / 3.0
        vol = bar.volume if bar.volume and bar.volume > 0 else 1.0
        self._pv += typical * vol
        self._v += vol
        self.value = self._pv / self._v
        return self.value

    @property
    def ready(self) -> bool:
        return self.value is not None


class RollingWindow:
    """Fixed-length history of recent values (newest last)."""

    def __init__(self, size: int):
        self._d: deque = deque(maxlen=size)

    def append(self, x) -> None:
        self._d.append(x)

    def __len__(self) -> int:
        return len(self._d)

    def __getitem__(self, i):
        return self._d[i]

    @property
    def full(self) -> bool:
        return len(self._d) == self._d.maxlen

    def values(self) -> list:
        return list(self._d)
