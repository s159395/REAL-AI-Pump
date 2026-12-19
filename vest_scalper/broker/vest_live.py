"""Live order execution on Vest (one VestBroker per market).

Entry flow:
  1. MARKET order with a worst-acceptable price (``max_slippage_bps`` past the
     current mid), polled until FILLED or REJECTED;
  2. reduce-only STOP_LOSS and TAKE_PROFIT orders at the strategy's distances
     from the actual fill price;
  3. the stop order is read back. If it can't be confirmed, the position is
     flattened at once: the bot never holds a position without a working stop.

The broker then watches the account: when the position disappears it works out
whether the stop or the target filled, books the trade and cancels the other
order. It never touches a position it didn't open.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Callable, Optional

from ..models import Bar, Bracket, Market, OpenPosition, Signal, TradeRecord
from .base import Broker
from .vest_client import OPEN_STATUSES, VestClient, VestError, account_positions

log = logging.getLogger("vest_scalper.live")


class AccountCache:
    """Shares one GET /account between all markets for a few seconds."""

    def __init__(self, client: VestClient, ttl: float = 5.0, clock=time.monotonic):
        self.client = client
        self.ttl = ttl
        self._clock = clock
        self._data: Optional[dict] = None
        self._at = -1e18

    def get(self, max_age: Optional[float] = None) -> dict:
        age = self.ttl if max_age is None else max_age
        if self._data is None or self._clock() - self._at > age:
            self._data = self.client.account()
            self._at = self._clock()
        return self._data

    def invalidate(self) -> None:
        self._data = None

    def position(self, symbol: str, max_age: Optional[float] = None) -> Optional[dict]:
        return account_positions(self.get(max_age)).get(symbol)


class VestBroker(Broker):
    def __init__(
        self,
        client: VestClient,
        market: Market,
        account: AccountCache,
        price_source: Optional[Callable[[str], Optional[float]]] = None,
        max_slippage_bps: float = 25.0,
        fill_timeout: float = 6.0,
        position_poll_seconds: float = 2.0,
        sleep=time.sleep,
    ):
        self.c = client
        self.m = market
        self.acct = account
        self.price_source = price_source
        self.max_slip = float(max_slippage_bps) / 1e4
        self.fill_timeout = float(fill_timeout)
        self.pos_poll = float(position_poll_seconds)
        self.sleep = sleep
        self.position: Optional[OpenPosition] = None
        self.stop_id: Optional[str] = None
        self.target_id: Optional[str] = None
        self.foreign = False  # a position on this market that the bot did not open
        self.last_price: Optional[float] = None
        self._closed: list[TradeRecord] = []

    # ---- helpers -----------------------------------------------------------
    @property
    def is_flat(self) -> bool:
        return self.position is None and not self.foreign

    def _api_position(self, fresh: bool = False) -> Optional[dict]:
        if fresh:
            self.acct.invalidate()
        # Poll fast while holding a position; when flat the cache's slower refresh is enough.
        return self.acct.position(self.m.symbol, max_age=self.pos_poll if self.position is not None else None)

    def _ref_price(self, fallback: Optional[float]) -> Optional[float]:
        px = self.price_source(self.m.symbol) if self.price_source else None
        return px or self.last_price or fallback

    def _pop_closed(self) -> list[TradeRecord]:
        out, self._closed = self._closed, []
        return out

    def _fee(self, order: Optional[dict], price: float, size: float) -> float:
        try:
            if order and order.get("fees") not in (None, ""):
                return abs(float(order["fees"]))
        except (TypeError, ValueError):
            pass
        return self.m.taker_fee * abs(price * size)

    @staticmethod
    def _fill_price(order: Optional[dict]) -> Optional[float]:
        if not order:
            return None
        for k in ("avgFilledPrice", "lastFilledPrice"):
            v = order.get(k)
            if v not in (None, "", "0"):
                try:
                    return float(v)
                except (TypeError, ValueError):
                    continue
        return None

    def _trade(self, exit_price: float, now: datetime, reason: str, exit_fee: float) -> TradeRecord:
        pos = self.position
        assert pos is not None
        rec = TradeRecord(
            symbol=pos.symbol, strategy=pos.strategy, side=pos.side, size=pos.size,
            entry_time=pos.entry_time, entry_price=pos.entry_price, exit_time=now, exit_price=exit_price,
            gross_pnl=(exit_price - pos.entry_price) * pos.side.sign * pos.size,
            fees=pos.entry_fee + exit_fee, exit_reason=reason, reason=pos.reason,
            initial_risk=pos.one_r,
        )
        self.position = None
        return rec

    def _cancel(self, order_id: Optional[str]) -> None:
        if not order_id:
            return
        try:
            self.c.cancel_order(order_id)
        except VestError as exc:
            log.debug("cancel %s: %s", order_id, exc)

    def _cancel_protection(self) -> None:
        self._cancel(self.stop_id)
        self._cancel(self.target_id)
        self.stop_id = self.target_id = None

    def cancel_all_open(self) -> int:
        """Cancel every working order on this market (used at start-up when flat)."""
        n = 0
        for o in self.c.open_orders(self.m.symbol):
            self._cancel(str(o.get("id")))
            n += 1
        return n

    # ---- entry -------------------------------------------------------------
    def submit_entry(self, signal: Signal, size: float, bracket: Bracket, now: datetime,
                     risk_dollars: float = 0.0) -> bool:
        if not self.is_flat or size <= 0:
            return False
        m, side = self.m, signal.side
        ref = self._ref_price(signal.entry_ref) or signal.entry_ref
        worst = ref * (1 + side.sign * self.max_slip)
        try:
            resp = self.c.place_order(m.symbol, side.is_buy, m.fmt_size(size), "MARKET", m.fmt_price(worst))
        except VestError as exc:
            log.error("%s entry rejected: %s", m.symbol, exc)
            return False
        order = self.c.wait_order(str(resp["id"]), timeout=self.fill_timeout, sleep=self.sleep)
        status = (order or {}).get("status")
        api = self._api_position(fresh=True)
        if status != "FILLED" and api is None:
            if status in OPEN_STATUSES:
                self._cancel(str(resp["id"]))
            log.error("%s entry not filled (status %s, code %s)", m.symbol, status, (order or {}).get("code"))
            return False
        fill = self._fill_price(order) or (api or {}).get("entry") or ref
        filled = float((api or {}).get("size") or size)
        stop, target = bracket.prices(m, side, fill)
        self.position = OpenPosition(
            symbol=m.symbol, side=side, size=filled, entry_price=fill, entry_time=now,
            stop_price=stop, target_price=target, strategy=signal.strategy, reason=signal.reason,
            initial_stop=stop, entry_fee=self._fee(order, fill, filled),
            planned_risk=risk_dollars * (filled / size) if size else risk_dollars,
        )
        log.info("%s %s %s filled @ %s (slippage %+.1f bps vs %s)", m.symbol, side.name, m.fmt_size(filled),
                 m.fmt_price(fill), (fill - ref) / ref * 1e4 * side.sign, m.fmt_price(ref))
        if not self._place_protection(stop, target):
            log.critical("%s: could not confirm a working stop order - flattening now", m.symbol)
            closed = self.flatten("no stop confirmed", fill, now)  # flatten() swaps self._closed
            self._closed.extend(closed)
        return True

    def _place_protection(self, stop: float, target: float) -> bool:
        pos = self.position
        assert pos is not None
        m, exit_buy, qty = self.m, not pos.side.is_buy, self.m.fmt_size(pos.size)
        try:
            self.stop_id = str(self.c.place_order(m.symbol, exit_buy, qty, "STOP_LOSS", m.fmt_price(stop),
                                                  reduce_only=True)["id"])
        except VestError as exc:
            log.error("%s stop order rejected: %s", m.symbol, exc)
            return False
        try:
            self.target_id = str(self.c.place_order(m.symbol, exit_buy, qty, "TAKE_PROFIT", m.fmt_price(target),
                                                    reduce_only=True)["id"])
        except VestError as exc:
            log.warning("%s take-profit rejected (%s); the stop and time stop still protect the trade",
                        m.symbol, exc)
        try:
            o = self.c.order(self.stop_id)
        except VestError as exc:
            log.error("%s could not read back the stop order: %s", m.symbol, exc)
            return False
        st = (o or {}).get("status")
        if st in OPEN_STATUSES or st == "FILLED":  # FILLED: it triggered at once; sync() books it
            return True
        log.error("%s stop order status %s (code %s)", m.symbol, st, (o or {}).get("code"))
        return False

    # ---- monitoring ----------------------------------------------------------
    def _find_exit(self, ids: Optional[tuple[Optional[str], Optional[str]]] = None
                   ) -> tuple[Optional[float], str, Optional[dict]]:
        stop_id, target_id = ids if ids is not None else (self.stop_id, self.target_id)
        for oid, reason in ((stop_id, "stop"), (target_id, "target")):
            if not oid:
                continue
            try:
                o = self.c.order(oid)
            except VestError:
                continue
            if o and o.get("status") == "FILLED":
                return self._fill_price(o), reason, o
        return None, "closed on exchange", None

    def _booked_exit(self, bracket, price: Optional[float], now: datetime, reason: str) -> TradeRecord:
        pos = self.position
        assert pos is not None
        px, r, order = self._find_exit(bracket)
        exit_px = px or self.last_price or price or pos.entry_price
        return self._trade(exit_px, now, r if px else reason, self._fee(order, exit_px, pos.size))

    def sync(self, now: datetime) -> list[TradeRecord]:
        api = self._api_position()
        if self.position is None:
            if api is not None and not self.foreign:
                self.foreign = True
                log.warning("%s has a position the bot did not open (%s %s); not trading this market until "
                            "it is closed", self.m.symbol, "LONG" if api["is_long"] else "SHORT", api["size"])
            elif api is None and self.foreign:
                self.foreign = False
                log.info("%s outside position closed; trading resumes", self.m.symbol)
            return self._pop_closed()
        if api is None:
            px, reason, order = self._find_exit()
            pos = self.position
            exit_px = px or self.last_price or pos.stop_price
            if px is None:
                log.warning("%s position closed on the exchange without a matching stop/target fill "
                            "(liquidation or manual close?); booking it at %s", self.m.symbol,
                            self.m.fmt_price(exit_px))
            trade = self._trade(exit_px, now, reason, self._fee(order, exit_px, pos.size))
            self._cancel_protection()
            self._closed.append(trade)
        elif abs(api["size"] - self.position.size) > self.m.lot / 2:
            log.warning("%s position size changed on the exchange: %s -> %s", self.m.symbol,
                        self.position.size, api["size"])
            self.position.size = api["size"]
        return self._pop_closed()

    def heartbeat(self, now: datetime) -> list[TradeRecord]:
        return self.sync(now)

    def process_bar(self, bar: Bar) -> list[TradeRecord]:
        self.last_price = bar.close
        pos = self.position
        if pos is not None:
            fav = (bar.high - pos.entry_price) if pos.side.is_buy else (pos.entry_price - bar.low)
            pos.max_favorable = max(pos.max_favorable, fav)
        return self.sync(bar.ts)

    # ---- changes ---------------------------------------------------------------
    def modify_stop(self, new_stop: float) -> bool:
        pos = self.position
        if pos is None or self.stop_id is None:
            return False
        m = self.m
        try:
            new_id = str(self.c.place_order(m.symbol, not pos.side.is_buy, m.fmt_size(pos.size), "STOP_LOSS",
                                            m.fmt_price(new_stop), reduce_only=True)["id"])
        except VestError as exc:
            log.warning("%s could not move stop to %s: %s", m.symbol, m.fmt_price(new_stop), exc)
            return False
        old, self.stop_id = self.stop_id, new_id
        self._cancel(old)  # place-then-cancel: never a moment without a stop
        pos.stop_price = m.round_price(new_stop)
        return True

    def flatten(self, reason: str, price: float, now: datetime) -> list[TradeRecord]:
        if self.position is None:
            return self._pop_closed()
        pos, m = self.position, self.m
        # Remember the bracket ids: if the stop or target fills while we are closing,
        # the trade must be booked at that fill, not at our reference price.
        bracket = (self.stop_id, self.target_id)
        api = self._api_position(fresh=True)
        if api is None:  # already closed (e.g. the stop filled between polls)
            self._closed.append(self._booked_exit(bracket, price, now, reason))
            self._cancel_protection()
            return self._pop_closed()
        self._cancel_protection()
        ref = self._ref_price(price) or pos.entry_price
        slip = self.max_slip * 2
        exit_px, exit_order = None, None
        for attempt in range(3):
            worst = ref * (1 - pos.side.sign * slip)
            try:
                resp = self.c.place_order(m.symbol, not pos.side.is_buy, m.fmt_size(api["size"]), "MARKET",
                                          m.fmt_price(worst), reduce_only=True)
                exit_order = self.c.wait_order(str(resp["id"]), timeout=self.fill_timeout, sleep=self.sleep)
                if exit_order and exit_order.get("status") == "FILLED":
                    exit_px = self._fill_price(exit_order)
                    break
                log.error("%s flatten order status %s (code %s)", m.symbol, (exit_order or {}).get("status"),
                          (exit_order or {}).get("code"))
            except VestError as exc:
                log.error("%s flatten attempt %d failed: %s", m.symbol, attempt + 1, exc)
            api = self._api_position(fresh=True)
            if api is None:
                break
            slip *= 2
        if exit_px is None and self._api_position(fresh=True) is None:
            # Our close never filled but the position is gone: the stop/target got there first.
            self._closed.append(self._booked_exit(bracket, price, now, reason))
            return self._pop_closed()
        if self._api_position(fresh=True) is not None:
            log.critical("%s FLATTEN FAILED - the position is still open on Vest. CHECK YOUR ACCOUNT NOW.",
                         m.symbol)
            if self.stop_id is None and not self._place_protection(pos.stop_price, pos.target_price):
                log.critical("%s could not restore the protective stop either", m.symbol)
            return self._pop_closed()
        exit_px = exit_px or ref
        self._closed.append(self._trade(exit_px, now, reason, self._fee(exit_order, exit_px, pos.size)))
        return self._pop_closed()
