"""Vest REST client and signing tests with a fake HTTP session (no network)."""

from datetime import timezone

import pytest
from eth_abi import encode as abi_encode
from eth_account import Account
from eth_utils import keccak

from vest_scalper.broker.vest_client import (
    VestClient, VestError, account_equity, account_positions, address_of, cancel_digest, order_digest,
    recover_digest_signer, sign_digest, signer_proof,
)
from vest_scalper.data import parse_kline_rows

SIGNER = "0x" + "11" * 32
PRIMARY = "0x" + "22" * 32


class Resp:
    def __init__(self, status, data):
        self.status_code = status
        self._data = data
        self.text = str(data)

    def json(self):
        if isinstance(self._data, Exception):
            raise self._data
        return self._data


class FakeSession:
    def __init__(self, script):
        self.script = list(script)  # (method, path_suffix, Resp)
        self.sent = []

    def _next(self, method, url, **kw):
        self.sent.append((method, url, kw))
        m, suffix, resp = self.script.pop(0)
        assert m == method and url.endswith(suffix), f"expected {m} {suffix}, got {method} {url}"
        return resp

    def get(self, url, params=None, headers=None, timeout=None):
        return self._next("GET", url, params=params, headers=headers)

    def post(self, url, json=None, headers=None, timeout=None):
        return self._next("POST", url, json=json, headers=headers)


def client(script, **kw):
    s = FakeSession(script)
    return VestClient("https://api.test/v2", api_key="KEY", account_group=3, signing_key=SIGNER, session=s, **kw), s


# ---- signing ------------------------------------------------------------------
def test_order_digest_is_keccak_of_abi_encoded_fields():
    expected = keccak(abi_encode(
        ["uint256", "uint256", "string", "string", "bool", "string", "string", "bool"],
        [1700000000000, 1700000000001, "MARKET", "BTC-PERP", True, "0.0100", "60300.0", False]))
    assert order_digest(1700000000000, 1700000000001, "MARKET", "BTC-PERP", True, "0.0100", "60300.0", False) \
        == expected


def test_signature_is_prefixed_and_recovers_signing_address():
    d = order_digest(1, 2, "LIMIT", "ETH-PERP", False, "1.000", "3000.00", True)
    sig = sign_digest(d, SIGNER)
    assert sig.startswith("0x") and len(sig) == 132
    assert recover_digest_signer(d, sig) == address_of(SIGNER)
    # a different field gives a different digest
    assert order_digest(1, 2, "LIMIT", "ETH-PERP", True, "1.000", "3000.00", True) != d
    assert cancel_digest(1, 2, "abc") == keccak(abi_encode(["uint256", "uint256", "string"], [1, 2, "abc"]))


def test_signer_proof_recovers_primary_wallet():
    msg = signer_proof(address_of(SIGNER), 1800000000000)
    sig = Account.sign_message(msg, private_key=PRIMARY).signature
    assert Account.recover_message(msg, signature=sig) == address_of(PRIMARY)


# ---- transport ------------------------------------------------------------------
def test_private_get_sends_api_key_group_and_time():
    c, s = client([("GET", "/account", Resp(200, {"address": "0xa", "totalAccountValue": "123.5",
                                                     "positions": []}))])
    acct = c.account()
    assert account_equity(acct) == 123.5
    _, _, kw = s.sent[0]
    assert kw["headers"]["X-API-KEY"] == "KEY"
    assert kw["headers"]["xrestservermm"] == "restserver3"
    assert "time" in kw["params"]


def test_public_call_needs_no_key():
    s = FakeSession([("GET", "/exchangeInfo", Resp(200, {"symbols": [
        {"symbol": "BTC-PERP", "priceDecimals": 1, "sizeDecimals": 4, "takerFee": "0.0003",
         "initMarginRatio": "0.02", "asset": "crypto"}]}))])
    c = VestClient("https://api.test/v2", session=s)
    m = c.markets(["BTC-PERP"])["BTC-PERP"]
    assert (m.price_decimals, m.size_decimals, m.taker_fee, m.max_leverage) == (1, 4, 0.0003, 50.0)
    assert "X-API-KEY" not in s.sent[0][2]["headers"]


def test_unknown_market_raises():
    s = FakeSession([("GET", "/exchangeInfo", Resp(200, {"symbols": []}))])
    with pytest.raises(VestError):
        VestClient("https://api.test/v2", session=s).markets(["NOPE-PERP"])


def test_error_detail_is_surfaced():
    c, _ = client([("POST", "/orders", Resp(400, {"detail": {"msg": "insufficient margin", "code": 1007}}))])
    with pytest.raises(VestError) as ei:
        c.place_order("BTC-PERP", True, "0.0100", "MARKET", "60300.0")
    assert "insufficient margin" in str(ei.value) and ei.value.code == 1007


def test_place_order_body_and_signature():
    c, s = client([("POST", "/orders", Resp(200, {"id": "ord-1"}))], recv_window_ms=5000)
    res = c.place_order("BTC-PERP", False, "0.0100", "STOP_LOSS", "59000.0", reduce_only=True)
    assert res["id"] == "ord-1"
    body = s.sent[0][2]["json"]
    o = body["order"]
    assert o["symbol"] == "BTC-PERP" and o["isBuy"] is False and o["orderType"] == "STOP_LOSS"
    assert o["size"] == "0.0100" and o["limitPrice"] == "59000.0" and o["reduceOnly"] is True
    assert body["recvWindow"] == 5000
    d = order_digest(o["time"], o["nonce"], o["orderType"], o["symbol"], o["isBuy"], o["size"],
                     o["limitPrice"], o["reduceOnly"])
    assert recover_digest_signer(d, body["signature"]) == address_of(SIGNER)
    assert "timeInForce" not in o


def test_nonces_strictly_increase():
    c, _ = client([])
    ns = [c.next_nonce() for _ in range(50)]
    assert all(b > a for a, b in zip(ns, ns[1:]))


def test_cancel_body_and_signature():
    c, s = client([("POST", "/orders/cancel", Resp(200, {"id": "ord-9"}))])
    c.cancel_order("ord-9")
    body = s.sent[0][2]["json"]
    o = body["order"]
    assert o["id"] == "ord-9"
    assert recover_digest_signer(cancel_digest(o["time"], o["nonce"], "ord-9"), body["signature"]) \
        == address_of(SIGNER)


def test_register_signs_proof_with_primary():
    s = FakeSession([("POST", "/register", Resp(200, {"apiKey": "NEWKEY", "accGroup": 2}))])
    c = VestClient("https://api.test/v2", session=s)
    res = c.register(PRIMARY, address_of(SIGNER))
    assert res["apiKey"] == "NEWKEY" and res["accGroup"] == 2
    body = s.sent[0][2]["json"]
    assert body["signingAddr"] == address_of(SIGNER).lower()
    assert body["primaryAddr"] == address_of(PRIMARY).lower()
    msg = signer_proof(address_of(SIGNER), body["expiryTime"])
    assert Account.recover_message(msg, signature=body["signature"]) == address_of(PRIMARY)


# ---- klines ---------------------------------------------------------------------------
def test_klines_wrapped_newest_first_current_column_order():
    t = 1_790_000_040_000
    rows = [[t + 60000, "101", "102", "100", "101.5", "7.5", t + 119999, "760", 12],
            [t, "100", "101", "99", "100.5", "3.25", t + 59999, "330", 5]]
    c, _ = client([("GET", "/klines", Resp(200, {"data": rows}))])
    bars = c.klines("BTC-PERP")
    assert [b.close for b in bars] == [100.5, 101.5]  # oldest first
    assert bars[0].volume == 3.25 and bars[1].volume == 7.5
    assert bars[0].ts.tzinfo == timezone.utc


def test_klines_older_column_order():
    t = 1_790_000_040_000
    rows = [[t, "100", "101", "99", "100.5", t + 59999, "4.5", "450", 9]]
    assert parse_kline_rows(rows)[0].volume == 4.5


def test_klines_range_pages_back_until_start():
    t = 1_790_000_040_000
    page = lambda start: [[start + i * 60000, "1", "2", "0.5", "1.5", "1", start + i * 60000 + 59999] for i in range(3)]
    c, s = client([
        ("GET", "/klines", Resp(200, {"data": page(t)})),
        ("GET", "/klines/history", Resp(200, {"data": page(t - 180000)})),
        ("GET", "/klines/history", Resp(200, {"data": []})),
    ])
    bars = c.klines_range("BTC-PERP", t - 600000)
    assert len(bars) == 6
    assert s.sent[1][2]["params"]["endTime"] == t - 1


def test_account_positions_skips_zero_size():
    acct = {"positions": [{"symbol": "BTC-PERP", "isLong": False, "size": "0.02", "entryPrice": "60000",
                           "markPrice": "59900", "unrealizedPnl": "2"},
                          {"symbol": "ETH-PERP", "isLong": True, "size": "0", "entryPrice": "0"}]}
    pos = account_positions(acct)
    assert list(pos) == ["BTC-PERP"] and pos["BTC-PERP"]["is_long"] is False and pos["BTC-PERP"]["size"] == 0.02
