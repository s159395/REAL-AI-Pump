"""Self-test command against the fake TopstepX API."""

from datetime import date, timedelta

from topstep_bot.config import DEFAULTS
from topstep_bot.selftest import run_selftest

from .helpers import bar, ct
from .test_runner import FakeClient

D = date(2026, 1, 6)
NOW = ct(D, 9, 30)


def client(convention="signed"):
    bars = [bar(NOW - timedelta(minutes=10 - i), 20030, 20031, 20029, 20030) for i in range(10)]
    c = FakeClient(bars)
    c.conv = convention
    c.price = 20030.0
    return c


def run(c):
    lines = []
    ok = run_selftest(DEFAULTS, c, 1, out=lines.append, now_fn=lambda: NOW, sleep=lambda s: None)
    return ok, "\n".join(lines)


def test_selftest_passes_and_leaves_account_clean():
    c = client("signed")
    ok, log = run(c)
    assert ok, log
    assert "tick convention 'signed'" in log
    assert "[FAIL]" not in log
    assert c.positions == [] and c.orders == {}
    modifies = [x for x in c.calls if x[0] == "modify"]
    assert modifies and modifies[0][2] == 20021.0  # stop moved up 4 ticks from 20020


def test_selftest_detects_unsigned_convention():
    ok, log = run(client("unsigned"))
    assert ok, log
    assert "tick convention 'unsigned'" in log


def test_selftest_fails_safely_when_stop_lands_on_wrong_side():
    c = client("broken")
    ok, log = run(c)
    assert not ok
    assert "[FAIL] filled with server-side stop + target verified" in log
    assert c.positions == [] and c.orders == {}  # flattened, nothing left working


def test_selftest_refuses_when_position_already_open():
    c = client()
    c.positions = [{"contractId": "CON.F.US.MNQ.H26", "size": 1, "type": 1, "averagePrice": 1.0}]
    ok, log = run(c)
    assert not ok and "close it in TopstepX first" in log
    assert not [x for x in c.calls if x[0] == "place"]


def test_selftest_needs_live_price():
    c = client()
    c.all_bars = []
    ok, log = run(c)
    assert not ok and "market open" in log
