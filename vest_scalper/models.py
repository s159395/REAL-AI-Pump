"""Core data types shared by strategies, brokers, the engine and the backtester.

Vest perpetuals are quoted in USDC and sized in units of the base asset
(e.g. 0.015 BTC), so sizes are floats rounded to the market's size decimals,
and fees are a fraction of notional on every fill.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Optional


class Side(Enum):
    LONG = 1
    SHORT = -1

    @property
    def sign(self) -> int:
        return self.value

    @property
    def is_buy(self) -> bool:
        return self is Side.LONG

    def opposite(self) -> "Side":
        return Side.SHORT if self is Side.LONG else Side.LONG


@dataclass(frozen=True)
class Bar:
    """An OHLCV bar. ``ts`` is the bar's OPEN time (timezone-aware, UTC)."""

    ts: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


@dataclass(frozen=True)
class Market:
    """A Vest perpetual market's trading specification.

    Live and paper trading read these from ``GET /exchangeInfo``. Backtests use
    the fallback specs in the config.
    """

    symbol: str
    price_decimals: int = 2
    size_decimals: int = 4
    taker_fee: float = 0.0005  # fraction of notional charged on each fill
    init_margin_ratio: float = 0.05  # 0.05 = 20x maximum leverage
    asset: str = "crypto"

    @property
    def tick(self) -> float:
        return 10.0 ** -self.price_decimals

    @property
    def lot(self) -> float:
        return 10.0 ** -self.size_decimals

    @property
    def max_leverage(self) -> float:
        return 1.0 / self.init_margin_ratio if self.init_margin_ratio > 0 else 1.0

    def round_price(self, price: float) -> float:
        return round(round(price / self.tick) * self.tick, self.price_decimals)

    def floor_size(self, size: float) -> float:
        lots = math.floor(abs(size) / self.lot + 1e-9)
        return round(lots * self.lot, self.size_decimals)

    def fmt_price(self, price: float) -> str:
        return f"{self.round_price(price):.{self.price_decimals}f}"

    def fmt_size(self, size: float) -> str:
        return f"{self.floor_size(size):.{self.size_decimals}f}"


@dataclass
class Signal:
    """A strategy's request to enter a trade.

    ``entry_ref`` is the price the strategy expects (usually the signal bar's
    close). The stop and target distances from ``entry_ref`` are re-applied to
    the actual fill price, so a worse fill never widens the risk.
    """

    symbol: str
    side: Side
    entry_ref: float
    stop: float
    target: float
    strategy: str
    reason: str
    ts: datetime

    @property
    def risk_per_unit(self) -> float:
        return abs(self.entry_ref - self.stop)

    @property
    def reward_per_unit(self) -> float:
        return abs(self.target - self.entry_ref)

    @property
    def reward_r(self) -> float:
        return self.reward_per_unit / self.risk_per_unit if self.risk_per_unit > 0 else 0.0


@dataclass
class Bracket:
    """Stop and target as price distances from the fill price."""

    stop_dist: float
    target_dist: float

    def prices(self, market: Market, side: Side, fill_price: float) -> tuple[float, float]:
        stop = fill_price - side.sign * self.stop_dist
        target = fill_price + side.sign * self.target_dist
        return market.round_price(stop), market.round_price(target)


@dataclass
class OpenPosition:
    symbol: str
    side: Side
    size: float
    entry_price: float
    entry_time: datetime
    stop_price: float
    target_price: float
    strategy: str
    reason: str
    initial_stop: float = 0.0
    entry_fee: float = 0.0
    planned_risk: float = 0.0  # $ the sizing expected to lose at the stop, costs included (= 1R)
    moved_to_breakeven: bool = False
    max_favorable: float = 0.0  # best excursion in price units

    def unrealized(self, price: float) -> float:
        return (price - self.entry_price) * self.side.sign * self.size

    @property
    def notional(self) -> float:
        return abs(self.size * self.entry_price)

    @property
    def initial_risk_per_unit(self) -> float:
        return abs(self.entry_price - self.initial_stop)

    @property
    def one_r(self) -> float:
        return self.planned_risk if self.planned_risk > 0 else self.initial_risk_per_unit * self.size


@dataclass
class TradeRecord:
    symbol: str
    strategy: str
    side: Side
    size: float
    entry_time: datetime
    entry_price: float
    exit_time: datetime
    exit_price: float
    gross_pnl: float
    fees: float
    exit_reason: str
    reason: str = ""
    initial_risk: float = 0.0  # 1R: the $ the trade was sized to lose at its stop, costs included
    trading_day: Optional[object] = None
    extra: dict = field(default_factory=dict)

    @property
    def net_pnl(self) -> float:
        return self.gross_pnl - self.fees

    @property
    def r_multiple(self) -> float:
        if self.initial_risk <= 0:
            return 0.0
        return self.net_pnl / self.initial_risk

    @property
    def hold_minutes(self) -> float:
        return (self.exit_time - self.entry_time).total_seconds() / 60.0
