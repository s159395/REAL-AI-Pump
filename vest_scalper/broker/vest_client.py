"""Vest Markets REST client and request signing.

Authentication, as Vest's API works (verify against Vest's API docs):
  * Your wallet (the *primary* key) signs an EIP-712 ``SignerProof`` that
    approves a separate *signing* key. ``POST /register`` returns an API key and
    an account group. This is done once with ``python -m vest_scalper register``.
  * Private requests send ``X-API-KEY`` and ``xrestservermm: restserver<group>``.
  * Orders and cancels are signed by the signing key: keccak256 of the
    ABI-encoded fields, signed as an Ethereum personal message (EIP-191).

The primary key is only needed for registration. Trading needs the signing key,
the API key and the account group.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Optional

import requests
from eth_abi import encode as abi_encode
from eth_account import Account
from eth_account.messages import encode_defunct, encode_typed_data
from eth_utils import keccak, to_checksum_address

from ..data import ONE_MIN_MS, parse_kline_rows
from ..models import Bar, Market

log = logging.getLogger("vest_scalper.client")

DEFAULT_REST = "https://server-prod.hz.vestmarkets.com/v2"
DEFAULT_ROUTER = "0x919386306C47b2Fe1036e3B4F7C40D22D2461a23"

OPEN_STATUSES = ("NEW", "PARTIALLY_FILLED")
DONE_STATUSES = ("FILLED", "CANCELLED", "REJECTED")


class VestError(Exception):
    def __init__(self, message: str, status: Optional[int] = None, code: Any = None):
        super().__init__(message)
        self.status = status
        self.code = code


# ---------------------------------------------------------------------------
# Signing (pure functions, unit-tested)
# ---------------------------------------------------------------------------
def order_digest(time_ms: int, nonce: int, order_type: str, symbol: str, is_buy: bool,
                 size: str, limit_price: str, reduce_only: bool) -> bytes:
    return keccak(abi_encode(
        ["uint256", "uint256", "string", "string", "bool", "string", "string", "bool"],
        [int(time_ms), int(nonce), order_type, symbol, bool(is_buy), size, limit_price, bool(reduce_only)],
    ))


def cancel_digest(time_ms: int, nonce: int, order_id: str) -> bytes:
    return keccak(abi_encode(["uint256", "uint256", "string"], [int(time_ms), int(nonce), str(order_id)]))


def sign_digest(digest: bytes, private_key: str) -> str:
    sig = Account.sign_message(encode_defunct(primitive=digest), private_key=private_key).signature
    h = sig.hex()
    return h if h.startswith("0x") else "0x" + h


def recover_digest_signer(digest: bytes, signature: str) -> str:
    return Account.recover_message(encode_defunct(primitive=digest), signature=signature)


def signer_proof(signing_addr: str, expiry_ms: int, router: str = DEFAULT_ROUTER):
    """The EIP-712 message the primary wallet signs to approve a signing key."""
    return encode_typed_data(
        domain_data={"name": "VestRouterV2", "version": "0.0.1", "verifyingContract": to_checksum_address(router)},
        message_types={"SignerProof": [
            {"name": "approvedSigner", "type": "address"},
            {"name": "signerExpiry", "type": "uint256"},
        ]},
        message_data={"approvedSigner": to_checksum_address(signing_addr), "signerExpiry": int(expiry_ms)},
    )


def address_of(private_key: str) -> str:
    return Account.from_key(private_key).address


# ---------------------------------------------------------------------------
# Response helpers
# ---------------------------------------------------------------------------
def _unwrap(body: Any, key: Optional[str] = None) -> Any:
    """Some endpoints wrap their payload in {"data": ...}; accept both shapes."""
    if isinstance(body, dict):
        if key and key in body:
            return body[key]
        if "data" in body:
            inner = body["data"]
            if key and isinstance(inner, dict) and key in inner:
                return inner[key]
            return inner
    return body


def account_equity(account: dict) -> float:
    if account.get("totalAccountValue") not in (None, ""):
        return float(account["totalAccountValue"])
    usdc = next((b for b in account.get("balances", []) if b.get("asset") == "USDC"), None)
    bal = float(usdc["total"]) if usdc else 0.0
    return bal + sum(float(p.get("unrealizedPnl") or 0) for p in account.get("positions", []))


def account_positions(account: dict) -> dict[str, dict]:
    """symbol -> {"is_long", "size", "entry", "mark", "unrealized"} for non-zero positions."""
    out = {}
    for p in account.get("positions", []) or []:
        try:
            size = abs(float(p.get("size") or 0))
        except (TypeError, ValueError):
            continue
        if size <= 0:
            continue
        out[p["symbol"]] = {
            "is_long": bool(p.get("isLong", True)),
            "size": size,
            "entry": float(p.get("entryPrice") or 0),
            "mark": float(p.get("markPrice") or 0),
            "unrealized": float(p.get("unrealizedPnl") or 0),
        }
    return out


class VestClient:
    def __init__(
        self,
        base_url: str = DEFAULT_REST,
        api_key: Optional[str] = None,
        account_group: Optional[int] = None,
        signing_key: Optional[str] = None,
        session: Optional[requests.Session] = None,
        timeout: float = 10.0,
        recv_window_ms: int = 10000,
    ):
        self.base = base_url.rstrip("/")
        self.api_key = api_key
        self.group = account_group
        self.signing_key = signing_key
        self.s = session or requests.Session()
        self.timeout = timeout
        self.recv_window = int(recv_window_ms)
        self._nonce = 0
        self._lock = threading.Lock()

    # ---- transport -------------------------------------------------------
    def _headers(self, private: bool) -> dict:
        h = {"Content-Type": "application/json", "Accept": "application/json"}
        if private:
            if not self.api_key or self.group is None:
                raise VestError("this call needs VEST_API_KEY and VEST_ACCOUNT_GROUP")
            h["X-API-KEY"] = self.api_key
            h["xrestservermm"] = f"restserver{self.group}"
        return h

    def _handle(self, resp, path: str) -> Any:
        try:
            body = resp.json()
        except ValueError:
            body = None
        if resp.status_code >= 400:
            msg, code = None, None
            if isinstance(body, dict):
                d = body.get("detail")
                if isinstance(d, dict):
                    msg, code = d.get("msg"), d.get("code")
                elif d:
                    msg = str(d)
                msg = msg or body.get("msg") or body.get("message")
                code = code if code is not None else body.get("code")
            raise VestError(f"{path}: HTTP {resp.status_code} {msg or getattr(resp, 'text', '')[:200]}",
                            resp.status_code, code)
        if isinstance(body, dict) and isinstance(body.get("detail"), dict) and body["detail"].get("msg"):
            raise VestError(f"{path}: {body['detail']['msg']}", resp.status_code, body["detail"].get("code"))
        return body

    def get(self, path: str, params: Optional[dict] = None, private: bool = False) -> Any:
        params = {k: v for k, v in (params or {}).items() if v is not None}
        if private:
            params.setdefault("time", int(time.time() * 1000))
        resp = self.s.get(self.base + path, params=params, headers=self._headers(private), timeout=self.timeout)
        return self._handle(resp, path)

    def post(self, path: str, body: dict, private: bool = False) -> Any:
        resp = self.s.post(self.base + path, json=body, headers=self._headers(private), timeout=self.timeout)
        return self._handle(resp, path)

    def next_nonce(self) -> int:
        with self._lock:
            self._nonce = max(int(time.time() * 1000), self._nonce + 1)
            return self._nonce

    # ---- public market data ------------------------------------------------
    def exchange_info(self, symbols: Optional[list[str]] = None) -> list[dict]:
        params = {"symbols": ",".join(symbols)} if symbols else None
        return list(_unwrap(self.get("/exchangeInfo", params), "symbols") or [])

    def markets(self, symbols: list[str]) -> dict[str, Market]:
        info = {s["symbol"]: s for s in self.exchange_info(symbols)}
        out = {}
        for sym in symbols:
            s = info.get(sym)
            if s is None:
                raise VestError(f"market {sym} not found on Vest (run `python -m vest_scalper markets`)")
            out[sym] = Market(
                symbol=sym,
                price_decimals=int(s.get("priceDecimals", 2)),
                size_decimals=int(s.get("sizeDecimals", 3)),
                taker_fee=float(s.get("takerFee") or 0.0005),
                init_margin_ratio=float(s.get("initMarginRatio") or 0.05),
                asset=str(s.get("asset", "crypto")),
            )
        return out

    def ticker_latest(self, symbols: list[str]) -> list[dict]:
        return list(_unwrap(self.get("/ticker/latest", {"symbols": ",".join(symbols)}), "tickers") or [])

    def depth(self, symbol: str, limit: int = 10) -> tuple[list, list]:
        body = _unwrap(self.get("/depth", {"symbol": symbol, "limit": limit}))
        bids = [(float(p), float(q)) for p, q in (body or {}).get("bids", [])]
        asks = [(float(p), float(q)) for p, q in (body or {}).get("asks", [])]
        return bids, asks

    def klines(self, symbol: str, interval: str = "1m", limit: int = 500) -> list[Bar]:
        """Recent klines, oldest first. The newest one may still be forming."""
        body = self.get("/klines", {"symbol": symbol, "interval": interval, "limit": limit})
        return parse_kline_rows(_unwrap(body) or [], _interval_ms(interval))

    def klines_history(self, symbol: str, interval: str, end_ms: int, limit: int = 500) -> list[Bar]:
        body = self.get("/klines/history", {"symbol": symbol, "interval": interval, "endTime": int(end_ms),
                                            "limit": limit})
        return parse_kline_rows(_unwrap(body) or [], _interval_ms(interval))

    def klines_range(self, symbol: str, start_ms: int, interval: str = "1m",
                     max_pages: int = 2000) -> list[Bar]:
        """Page backwards from now until ``start_ms``. Stops early if the API serves no older data."""
        bars = {b.ts: b for b in self.klines(symbol, interval)}
        pages = 0
        while bars and pages < max_pages:
            oldest = min(bars)
            oldest_ms = int(oldest.timestamp() * 1000)
            if oldest_ms <= start_ms:
                break
            try:
                older = self.klines_history(symbol, interval, oldest_ms - 1)
            except VestError as exc:
                log.warning("history paging stopped at %s: %s", oldest, exc)
                break
            new = [b for b in older if b.ts < oldest]
            if not new:
                break
            for b in new:
                bars[b.ts] = b
            pages += 1
        return [bars[k] for k in sorted(bars) if int(k.timestamp() * 1000) >= start_ms]

    # ---- private: account ----------------------------------------------------
    def account(self) -> dict:
        return _unwrap(self.get("/account", private=True)) or {}

    def orders(self, **filters) -> list[dict]:
        body = _unwrap(self.get("/orders", filters, private=True))
        return list(body or []) if isinstance(body, list) else list((body or {}).get("orders", []))

    def order(self, order_id: str) -> Optional[dict]:
        rows = self.orders(id=order_id)
        for r in rows:
            if str(r.get("id")) == str(order_id):
                return r
        return rows[0] if rows else None

    def open_orders(self, symbol: Optional[str] = None) -> list[dict]:
        return [o for o in self.orders(symbol=symbol, status="NEW") if o.get("status") in OPEN_STATUSES]

    def set_leverage(self, symbol: str, value: int) -> Any:
        return self.post("/account/leverage", {"time": int(time.time() * 1000), "symbol": symbol,
                                               "value": int(value)}, private=True)

    # ---- private: orders --------------------------------------------------------
    def place_order(self, symbol: str, is_buy: bool, size: str, order_type: str, limit_price: str,
                    reduce_only: bool = False, time_in_force: Optional[str] = None) -> dict:
        """Place a signed order. ``size`` and ``limit_price`` are strings already rounded
        to the market's decimals (the signature covers the exact strings)."""
        if not self.signing_key:
            raise VestError("placing orders needs VEST_SIGNING_PRIVATE_KEY")
        now = int(time.time() * 1000)
        nonce = self.next_nonce()
        sig = sign_digest(order_digest(now, nonce, order_type, symbol, is_buy, size, limit_price, reduce_only),
                          self.signing_key)
        order = {"time": now, "nonce": nonce, "symbol": symbol, "isBuy": bool(is_buy), "size": size,
                 "orderType": order_type, "limitPrice": limit_price, "reduceOnly": bool(reduce_only)}
        if time_in_force and order_type == "LIMIT":
            order["timeInForce"] = time_in_force
        body = _unwrap(self.post("/orders", {"order": order, "recvWindow": self.recv_window, "signature": sig},
                                 private=True))
        if not isinstance(body, dict) or "id" not in body:
            raise VestError(f"/orders: unexpected response {body!r}")
        return body

    def cancel_order(self, order_id: str) -> Any:
        if not self.signing_key:
            raise VestError("cancelling orders needs VEST_SIGNING_PRIVATE_KEY")
        now = int(time.time() * 1000)
        nonce = self.next_nonce()
        sig = sign_digest(cancel_digest(now, nonce, order_id), self.signing_key)
        return self.post("/orders/cancel", {"order": {"time": now, "nonce": nonce, "id": str(order_id)},
                                            "recvWindow": self.recv_window, "signature": sig}, private=True)

    def wait_order(self, order_id: str, timeout: float = 6.0, poll: float = 0.25,
                   sleep=time.sleep) -> Optional[dict]:
        """Poll until the order is FILLED, CANCELLED or REJECTED (or the timeout)."""
        deadline = time.monotonic() + timeout
        last = None
        while True:
            try:
                last = self.order(order_id)
            except VestError as exc:
                log.debug("order lookup failed: %s", exc)
            if last is not None and last.get("status") in DONE_STATUSES:
                return last
            if time.monotonic() >= deadline:
                return last
            sleep(poll)

    # ---- registration ----------------------------------------------------------
    def register(self, primary_key: str, signing_addr: str, router: str = DEFAULT_ROUTER,
                 expiry_days: int = 30, network_type: int = 0) -> dict:
        expiry = int(time.time() * 1000) + int(expiry_days) * 86_400_000
        msg = signer_proof(signing_addr, expiry, router)
        sig = Account.sign_message(msg, private_key=primary_key).signature.hex()
        sig = sig if sig.startswith("0x") else "0x" + sig
        body = self.post("/register", {
            "signingAddr": signing_addr.lower(),
            "primaryAddr": address_of(primary_key).lower(),
            "signature": sig,
            "expiryTime": expiry,
            "networkType": int(network_type),
        })
        body = _unwrap(body)
        if not isinstance(body, dict) or "apiKey" not in body:
            raise VestError(f"/register: unexpected response {body!r}")
        body.setdefault("expiryTime", expiry)
        return body


def _interval_ms(interval: str) -> int:
    unit = {"m": 60_000, "h": 3_600_000, "d": 86_400_000, "w": 604_800_000}.get(interval[-1:], ONE_MIN_MS)
    try:
        return int(interval[:-1]) * unit
    except ValueError:
        return ONE_MIN_MS
