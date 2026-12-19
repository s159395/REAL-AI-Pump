"""Simulated broker for backtests and paper trading.

Fill model (deliberately pessimistic):
  * Vest klines are built from the order book mid, so every fill pays half the
    spread plus slippage (``half_spread_bps`` + ``slippage_bps``).
  * Market entries fill at the NEXT 1-minute bar's open.
  * Stop and target are re-applied as distances from the actual fill price.
  * Stop and take-profit orders are triggers that execute at market, so both
    pay the same spread + slippage. A bar that gaps through fills at its open.
  * A target needs price to trade ``target_through_bps`` past it.
  * If one bar touches both stop and target, the stop is assumed to fill first.
  * The taker fee is charged on the notional of every fill.
  * Funding is ignored (scalps last minutes; funding is charged hourly).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from ..models import Bar, Bracket, Market, OpenPosition, Side, Signal, TradeRecord
from .base import Broker


@dataclass
class _PendingEntry:
    signal: Signal
    size: float
    bracket: Bracket
    submitted: datetime
    risk_dollars: float = 0.0


class SimBroker(Broker):
    def __init__(
        self,
        market: Market,
        taker_fee: Optional[float] = None,
        slippage_bps: float = 1.0,
        half_spread_bps: float = 1.0,
        target_through_bps: float = 0.0,
    ):
        self.m = market
        self.fee = float(market.taker_fee if taker_fee is None else taker_fee)
        self.cost = (float(slippage_bps) + float(half_spread_bps)) / 1e4
        self.through = float(target_through_bps) / 1e4
        self.position: Optional[OpenPosition] = None
        self.pending: Optional[_PendingEntry] = None
        self.last_price: Optional[float] = None

    @property
    def is_flat(self) -> bool:
        return self.position is None and self.pending is None

    def submit_entry(self, signal: Signal, size: float, bracket: Bracket, now: datetime,
                     risk_dollars: float = 0.0) -> bool:
        if not self.is_flat or size <= 0:
            return False
        self.pending = _PendingEntry(signal, size, bracket, now, risk_dollars)
        return True

    def modify_stop(self, new_stop: float) -> bool:
        if self.position is None:
            return False
        self.position.stop_price = self.m.round_price(new_stop)
        return True

    def _exit_px(self, side: Side, ref: float) -> float:
        """Closing a long sells at the bid (below mid); closing a short buys at the ask."""
        return ref * (1 - side.sign * self.cost)

    def _close(self, price: float, ts: datetime, reason: str) -> TradeRecord:
        pos = self.position
        assert pos is not None
        gross = (price - pos.entry_price) * pos.side.sign * pos.size
        fees = pos.entry_fee + self.fee * abs(price * pos.size)
        rec = TradeRecord(
            symbol=pos.symbol,
            strategy=pos.strategy,
            side=pos.side,
            size=pos.size,
            entry_time=pos.entry_time,
            entry_price=pos.entry_price,
            exit_time=ts,
            exit_price=price,
            gross_pnl=gross,
            fees=fees,
            exit_reason=reason,
            reason=pos.reason,
            initial_risk=pos.one_r,
        )
        self.position = None
        return rec

    def process_bar(self, bar: Bar) -> list[TradeRecord]:
        closed: list[TradeRecord] = []
        bar_end = bar.ts + timedelta(minutes=1)
        entry_bar = False
        if self.pending is not None:
            pe, self.pending = self.pending, None
            side = pe.signal.side
            fill = bar.open * (1 + side.sign * self.cost)
            stop, target = pe.bracket.prices(self.m, side, fill)
            self.position = OpenPosition(
                symbol=self.m.symbol, side=side, size=pe.size, entry_price=fill, entry_time=bar.ts,
                stop_price=stop, target_price=target, strategy=pe.signal.strategy, reason=pe.signal.reason,
                initial_stop=stop, entry_fee=self.fee * abs(fill * pe.size), planned_risk=pe.risk_dollars,
            )
            entry_bar = True

        pos = self.position
        if pos is not None:
            s = pos.side
            if s is Side.LONG:
                if not entry_bar and bar.open <= pos.stop_price:
                    closed.append(self._close(self._exit_px(s, bar.open), bar_end, "stop"))
                elif not entry_bar and bar.open >= pos.target_price * (1 + self.through):
                    closed.append(self._close(self._exit_px(s, bar.open), bar_end, "target"))
                elif bar.low <= pos.stop_price:
                    closed.append(self._close(self._exit_px(s, pos.stop_price), bar_end, "stop"))
                elif bar.high >= pos.target_price * (1 + self.through):
                    closed.append(self._close(self._exit_px(s, pos.target_price), bar_end, "target"))
                else:
                    pos.max_favorable = max(pos.max_favorable, bar.high - pos.entry_price)
            else:
                if not entry_bar and bar.open >= pos.stop_price:
                    closed.append(self._close(self._exit_px(s, bar.open), bar_end, "stop"))
                elif not entry_bar and bar.open <= pos.target_price * (1 - self.through):
                    closed.append(self._close(self._exit_px(s, bar.open), bar_end, "target"))
                elif bar.high >= pos.stop_price:
                    closed.append(self._close(self._exit_px(s, pos.stop_price), bar_end, "stop"))
                elif bar.low <= pos.target_price * (1 - self.through):
                    closed.append(self._close(self._exit_px(s, pos.target_price), bar_end, "target"))
                else:
                    pos.max_favorable = max(pos.max_favorable, pos.entry_price - bar.low)
        self.last_price = bar.close
        return closed

    def flatten(self, reason: str, price: float, now: datetime) -> list[TradeRecord]:
        self.pending = None
        if self.position is None:
            return []
        return [self._close(self._exit_px(self.position.side, price), now, reason)]
