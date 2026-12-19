"""Shared fakes for the Vest scalper tests (no network)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from vest_scalper.broker.vest_client import VestError
from vest_scalper.models import Bar, Market

UTC = timezone.utc
T0 = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)
BTC = Market("BTC-PERP", price_decimals=1, size_decimals=4, taker_fee=0.0005, init_margin_ratio=0.05)
ETH = Market("ETH-PERP", price_decimals=2, size_decimals=3, taker_fee=0.0005, init_margin_ratio=0.05)


def bar(ts, o, h, l, c, v=10.0) -> Bar:
    return Bar(ts, o, h, l, c, v)


def flat_bars(start, n, price, wick=1.0):
    return [Bar(start + timedelta(minutes=i), price, price + wick, price - wick, price, 10.0) for i in range(n)]


class FakeVest:
    """In-memory Vest: MARKET orders fill at ``price``; STOP_LOSS / TAKE_PROFIT orders
    rest until ``move(price)`` triggers them. Implements the VestClient methods the
    live broker, runner and self-test use."""

    def __init__(self, price=60000.0, balance=10000.0, markets=None, fee=0.0005):
        self.price = {"BTC-PERP": price, "ETH-PERP": 3000.0}
        self.balance = balance
        self.fee = fee
        self.markets_ = markets or {"BTC-PERP": BTC, "ETH-PERP": ETH}
        self.positions: dict[str, dict] = {}
        self.orders: dict[str, dict] = {}
        self.calls: list = []
        self.reject: set[str] = set()  # order types to reject
        self.no_fill = False
        self.next_id = 0
        self.bars: dict[str, list[Bar]] = {}
        self.leverage = {}

    # ---- helpers ----
    def _id(self) -> str:
        self.next_id += 1
        return f"o{self.next_id}"

    def _fill(self, symbol, is_buy, size, price):
        pos = self.positions.get(symbol)
        notional = size * price
        fee = self.fee * notional
        self.balance -= fee
        if pos is None:
            self.positions[symbol] = {"isLong": is_buy, "size": size, "entryPrice": price}
        elif pos["isLong"] == is_buy:
            tot = pos["size"] + size
            pos["entryPrice"] = (pos["entryPrice"] * pos["size"] + price * size) / tot
            pos["size"] = tot
        else:
            closed = min(size, pos["size"])
            sign = 1 if pos["isLong"] else -1
            self.balance += (price - pos["entryPrice"]) * sign * closed
            pos["size"] = round(pos["size"] - closed, 10)
            if pos["size"] <= 1e-12:
                del self.positions[symbol]
        return fee

    def move(self, symbol, price):
        """Set the mark price and trigger resting stop / take-profit orders."""
        self.price[symbol] = price
        for o in list(self.orders.values()):
            if o["symbol"] != symbol or o["status"] != "NEW" or o["orderType"] not in ("STOP_LOSS", "TAKE_PROFIT"):
                continue
            lim = float(o["limitPrice"])
            sells = not o["isBuy"]
            if o["orderType"] == "STOP_LOSS":
                hit = price <= lim if sells else price >= lim
            else:
                hit = price >= lim if sells else price <= lim
            if hit and symbol in self.positions:
                size = min(float(o["size"]), self.positions[symbol]["size"])
                fee = self._fill(symbol, o["isBuy"], size, price)
                o.update(status="FILLED", avgFilledPrice=str(price), lastFilledPrice=str(price), fees=str(fee))
            elif hit:
                o.update(status="CANCELLED")

    # ---- VestClient surface ----
    def markets(self, symbols):
        return {s: self.markets_[s] for s in symbols}

    def exchange_info(self, symbols=None):
        return [{"symbol": m.symbol, "priceDecimals": m.price_decimals, "sizeDecimals": m.size_decimals,
                 "takerFee": str(m.taker_fee), "initMarginRatio": str(m.init_margin_ratio),
                 "tradingStatus": "TRADING", "asset": "crypto"} for m in self.markets_.values()]

    def ticker_latest(self, symbols):
        return [{"symbol": s, "markPrice": str(self.price[s])} for s in symbols]

    def depth(self, symbol, limit=10):
        p = self.price[symbol]
        return [(p - 0.5, 1.0)], [(p + 0.5, 1.0)]

    def klines(self, symbol, interval="1m", limit=500):
        return list(self.bars.get(symbol, []))

    def klines_range(self, symbol, start_ms, interval="1m"):
        return self.klines(symbol)

    def account(self):
        unreal = 0.0
        positions = []
        for s, p in self.positions.items():
            sign = 1 if p["isLong"] else -1
            u = (self.price[s] - p["entryPrice"]) * sign * p["size"]
            unreal += u
            positions.append({"symbol": s, "isLong": p["isLong"], "size": str(p["size"]),
                              "entryPrice": str(p["entryPrice"]), "markPrice": str(self.price[s]),
                              "unrealizedPnl": str(u)})
        return {"address": "0xabc0000000000000000000000000000000000001",
                "totalAccountValue": str(self.balance + unreal),
                "balances": [{"asset": "USDC", "total": str(self.balance), "locked": "0"}],
                "positions": positions}

    def set_leverage(self, symbol, value):
        self.leverage[symbol] = value
        return {"symbol": symbol, "value": value}

    def place_order(self, symbol, is_buy, size, order_type, limit_price, reduce_only=False, time_in_force=None):
        self.calls.append(("place", symbol, is_buy, size, order_type, limit_price, reduce_only))
        if order_type in self.reject:
            raise VestError(f"{order_type} rejected by fake exchange", 400, "TEST")
        oid = self._id()
        o = {"id": oid, "symbol": symbol, "isBuy": is_buy, "size": size, "orderType": order_type,
             "limitPrice": limit_price, "reduceOnly": reduce_only, "status": "NEW", "fees": None,
             "avgFilledPrice": None, "lastFilledPrice": None, "code": None}
        self.orders[oid] = o
        if order_type == "MARKET":
            px = self.price[symbol]
            within = px <= float(limit_price) if is_buy else px >= float(limit_price)
            if self.no_fill or not within:
                o.update(status="REJECTED", code="PRICE_PROTECTION")
            else:
                fee = self._fill(symbol, is_buy, float(size), px)
                o.update(status="FILLED", avgFilledPrice=str(px), lastFilledPrice=str(px), fees=str(fee))
        return {"id": oid}

    def cancel_order(self, order_id):
        self.calls.append(("cancel", order_id))
        o = self.orders.get(order_id)
        if o is None:
            raise VestError("unknown order", 404)
        if o["status"] == "NEW":
            o["status"] = "CANCELLED"
        return {"id": order_id}

    def order(self, order_id):
        o = self.orders.get(order_id)
        return dict(o) if o else None

    def wait_order(self, order_id, timeout=6.0, poll=0.25, sleep=None):
        return self.order(order_id)

    def open_orders(self, symbol=None):
        return [dict(o) for o in self.orders.values()
                if o["status"] == "NEW" and (symbol is None or o["symbol"] == symbol)]
