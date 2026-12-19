"""Public order-book feed over Vest's WebSocket.

Subscribes to ``<SYMBOL>@depth`` for each market and keeps the best bid and
ask, which the bot uses for its spread guard and for marking open positions
between bars. Protocol, as Vest's public socket behaves:
  * subscribe: {"method": "SUBSCRIBE", "params": ["BTC-PERP@depth"], "id": 1}
  * keepalive: {"method": "PING", "params": [], "id": n} at least every 60 s
  * frames:    {"channel": "BTC-PERP@depth", "data": {"bids": [[px, qty], ...],
                "asks": [...]}, "tsMs": ...}
If the socket is down or stale the runner falls back to REST (GET /depth).
"""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass
from typing import Optional

log = logging.getLogger("vest_scalper.ws")

PING_SECONDS = 15


@dataclass
class Quote:
    bid: float
    ask: float
    ts: float  # local monotonic time of the update

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2

    @property
    def spread_bps(self) -> float:
        m = self.mid
        return (self.ask - self.bid) / m * 1e4 if m > 0 else 0.0


class DepthFeed:
    def __init__(self, url: str, symbols: list[str], clock=time.monotonic):
        self.url = url
        self.symbols = list(symbols)
        self.quotes: dict[str, Quote] = {}
        self._clock = clock
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._ws = None
        self._id = 0
        self.connected = False

    # ---- message handling (pure, unit-tested) ---------------------------------
    def subscribe_message(self) -> str:
        self._id += 1
        return json.dumps({"method": "SUBSCRIBE", "params": [f"{s}@depth" for s in self.symbols], "id": self._id})

    def ping_message(self) -> str:
        self._id += 1
        return json.dumps({"method": "PING", "params": [], "id": self._id})

    def handle_message(self, text: str) -> None:
        try:
            frame = json.loads(text)
        except (ValueError, TypeError):
            return
        if not isinstance(frame, dict):
            return
        channel = frame.get("channel")
        if not channel or not str(channel).endswith("@depth"):
            return  # acks, pongs, other channels
        data = frame.get("data") or {}
        try:
            bids, asks = data.get("bids") or [], data.get("asks") or []
            if not bids or not asks:
                return
            bid, ask = float(bids[0][0]), float(asks[0][0])
        except (TypeError, ValueError, IndexError, AttributeError):
            return
        if bid <= 0 or ask <= 0 or ask < bid:
            return
        sym = str(channel)[: -len("@depth")]
        with self._lock:
            self.quotes[sym] = Quote(bid, ask, self._clock())

    def quote(self, symbol: str, max_age: float = 10.0) -> Optional[Quote]:
        with self._lock:
            q = self.quotes.get(symbol)
        if q is None or self._clock() - q.ts > max_age:
            return None
        return q

    # ---- connection -----------------------------------------------------------------
    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="vest-depth-feed", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        ws = self._ws
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass

    def _run(self) -> None:
        import websocket  # websocket-client

        backoff = 1.0
        while not self._stop.is_set():
            pinger_stop = threading.Event()

            def on_open(ws):
                nonlocal backoff
                backoff = 1.0
                self.connected = True
                ws.send(self.subscribe_message())
                log.info("depth feed connected (%s)", ", ".join(self.symbols))

                def pinger():
                    while not pinger_stop.wait(PING_SECONDS):
                        try:
                            ws.send(self.ping_message())
                        except Exception:
                            return

                threading.Thread(target=pinger, daemon=True).start()

            def on_message(ws, message):
                if isinstance(message, bytes):
                    message = message.decode("utf-8", "replace")
                self.handle_message(message)

            def on_error(ws, error):
                log.debug("depth feed error: %s", error)

            def on_close(ws, *args):
                self.connected = False

            self._ws = websocket.WebSocketApp(self.url, on_open=on_open, on_message=on_message,
                                              on_error=on_error, on_close=on_close)
            try:
                self._ws.run_forever(ping_interval=0)
            except Exception as exc:  # pragma: no cover - network dependent
                log.debug("depth feed crashed: %s", exc)
            pinger_stop.set()
            self.connected = False
            if self._stop.is_set():
                break
            log.warning("depth feed disconnected; reconnecting in %.0fs", backoff)
            if self._stop.wait(backoff):
                break
            backoff = min(backoff * 2, 30.0)
