"""Live broker, runner, WebSocket parser and self-test against an in-memory fake Vest."""

import copy
import json
from datetime import timedelta

import pytest

from tests.vest_helpers import BTC, T0, FakeVest, flat_bars
from vest_scalper.broker.vest_live import AccountCache, VestBroker
from vest_scalper.broker.vest_ws import DepthFeed
from vest_scalper.config import DEFAULTS
from vest_scalper.live import Runner
from vest_scalper.models import Bracket, Side, Signal
from vest_scalper.selftest import run_selftest


def broker(fake, **kw):
    kw.setdefault("position_poll_seconds", 0.0)
    return VestBroker(fake, BTC, AccountCache(fake, ttl=0.0), sleep=lambda s: None, **kw)


def long_signal(entry=60000.0, stop_dist=300.0, target_dist=600.0, side=Side.LONG):
    s = side.sign
    return Signal("BTC-PERP", side, entry, entry - s * stop_dist, entry + s * target_dist, "t", "test", T0)


def test_entry_places_reduce_only_stop_and_target_from_fill():
    fake = FakeVest(price=60010.0)
    b = broker(fake)
    assert b.submit_entry(long_signal(), 0.01, Bracket(300, 600), T0, risk_dollars=4.0)
    pos = b.position
    assert pos.entry_price == 60010.0 and pos.size == 0.01 and pos.planned_risk == pytest.approx(4.0)
    places = [c for c in fake.calls if c[0] == "place"]
    assert places[0][4] == "MARKET" and places[0][2] is True
    # worst acceptable price: 25 bps past the reference (the signal price; no live quote in this test)
    assert float(places[0][5]) == pytest.approx(BTC.round_price(60000 * 1.0025))
    sl = next(c for c in places if c[4] == "STOP_LOSS")
    tp = next(c for c in places if c[4] == "TAKE_PROFIT")
    assert sl[2] is False and sl[6] is True and float(sl[5]) == 59710.0
    assert tp[2] is False and tp[6] is True and float(tp[5]) == 60610.0


def test_short_entry_protection_on_correct_side():
    fake = FakeVest(price=60000.0)
    b = broker(fake)
    b.submit_entry(long_signal(side=Side.SHORT), 0.01, Bracket(300, 600), T0)
    sl = next(c for c in fake.calls if c[0] == "place" and c[4] == "STOP_LOSS")
    tp = next(c for c in fake.calls if c[0] == "place" and c[4] == "TAKE_PROFIT")
    assert sl[2] is True and float(sl[5]) == 60300.0
    assert tp[2] is True and float(tp[5]) == 59400.0


def test_rejected_entry_returns_false():
    fake = FakeVest()
    fake.no_fill = True
    b = broker(fake)
    assert not b.submit_entry(long_signal(), 0.01, Bracket(300, 600), T0)
    assert b.position is None and b.is_flat


def test_rejected_stop_flattens_immediately():
    fake = FakeVest()
    fake.reject = {"STOP_LOSS"}
    b = broker(fake)
    assert b.submit_entry(long_signal(), 0.01, Bracket(300, 600), T0)
    assert b.position is None and "BTC-PERP" not in fake.positions
    trades = b.heartbeat(T0)
    assert len(trades) == 1 and trades[0].exit_reason == "no stop confirmed"


def test_stop_fill_is_booked_and_target_cancelled():
    fake = FakeVest(price=60000.0)
    b = broker(fake)
    b.submit_entry(long_signal(), 0.01, Bracket(300, 600), T0)
    tp_id = b.target_id
    fake.move("BTC-PERP", 59650.0)
    trades = b.heartbeat(T0 + timedelta(minutes=3))
    assert len(trades) == 1
    t = trades[0]
    assert t.exit_reason == "stop" and t.exit_price == 59650.0
    assert t.gross_pnl == pytest.approx(-3.5)
    assert t.fees == pytest.approx(0.0005 * 0.01 * (60000 + 59650))
    assert fake.orders[tp_id]["status"] == "CANCELLED"
    assert b.is_flat


def test_target_fill_is_booked():
    fake = FakeVest(price=60000.0)
    b = broker(fake)
    b.submit_entry(long_signal(), 0.01, Bracket(300, 600), T0)
    fake.move("BTC-PERP", 60650.0)
    t = b.heartbeat(T0)[0]
    assert t.exit_reason == "target" and t.net_pnl > 0


def test_modify_stop_places_new_before_cancelling_old():
    fake = FakeVest()
    b = broker(fake)
    b.submit_entry(long_signal(), 0.01, Bracket(300, 600), T0)
    old = b.stop_id
    assert b.modify_stop(60050.0)
    i_place = max(i for i, c in enumerate(fake.calls) if c[0] == "place" and c[4] == "STOP_LOSS")
    i_cancel = next(i for i, c in enumerate(fake.calls) if c == ("cancel", old))
    assert i_place < i_cancel
    assert fake.orders[old]["status"] == "CANCELLED" and fake.orders[b.stop_id]["status"] == "NEW"
    assert b.position.stop_price == 60050.0


def test_flatten_closes_and_leaves_no_orders():
    fake = FakeVest()
    b = broker(fake)
    b.submit_entry(long_signal(), 0.01, Bracket(300, 600), T0)
    trades = b.flatten("test", 60000.0, T0)
    assert len(trades) == 1 and trades[0].exit_reason == "test"
    assert "BTC-PERP" not in fake.positions and not fake.open_orders("BTC-PERP")
    close = [c for c in fake.calls if c[0] == "place" and c[4] == "MARKET"][-1]
    assert close[6] is True and close[2] is False  # reduce-only sell


def test_foreign_position_blocks_trading():
    fake = FakeVest()
    fake.positions["BTC-PERP"] = {"isLong": True, "size": 0.5, "entryPrice": 59000.0}
    b = broker(fake)
    b.heartbeat(T0)
    assert b.foreign and not b.is_flat
    assert not b.submit_entry(long_signal(), 0.01, Bracket(300, 600), T0)
    del fake.positions["BTC-PERP"]
    b.heartbeat(T0)
    assert b.is_flat


# ---- WebSocket parser ------------------------------------------------------------------
def test_depth_feed_parses_frames_and_ignores_acks():
    now = [100.0]
    f = DepthFeed("wss://x", ["BTC-PERP"], clock=lambda: now[0])
    assert json.loads(f.subscribe_message())["params"] == ["BTC-PERP@depth"]
    f.handle_message('{"result": null, "id": 1}')
    f.handle_message('{"data": "pong"}')
    f.handle_message("not json")
    assert f.quote("BTC-PERP") is None
    f.handle_message(json.dumps({"channel": "BTC-PERP@depth",
                                 "data": {"bids": [["59999.5", "1"]], "asks": [["60000.5", "2"]]}}))
    q = f.quote("BTC-PERP")
    assert q.mid == 60000.0 and q.spread_bps == pytest.approx(1 / 60000 * 1e4)
    now[0] += 11
    assert f.quote("BTC-PERP") is None  # stale


# ---- runner --------------------------------------------------------------------------------
def run_cfg(**prop):
    c = copy.deepcopy(DEFAULTS)
    c["markets"]["symbols"] = ["BTC-PERP"]
    c["prop"].update(prop)
    return c


def test_live_refuses_until_prop_rules_verified(tmp_path):
    c = run_cfg()
    with pytest.raises(RuntimeError, match="rules_verified"):
        Runner(c, FakeVest(), mode="live").setup()


def test_live_refuses_with_existing_position(tmp_path):
    c = run_cfg(rules_verified=True)
    c["live"]["state_file"] = str(tmp_path / "s.json")
    fake = FakeVest()
    fake.positions["BTC-PERP"] = {"isLong": True, "size": 0.1, "entryPrice": 60000.0}
    with pytest.raises(RuntimeError, match="already open positions"):
        Runner(c, fake, mode="live").setup()


def test_live_setup_cancels_leftovers_sets_leverage_and_adopts_balance(tmp_path):
    c = run_cfg(rules_verified=True, starting_balance=10000.0)
    c["live"]["state_file"] = str(tmp_path / "s.json")
    c["live"]["journal_file"] = str(tmp_path / "t.csv")
    fake = FakeVest(balance=9800.0)
    fake.orders["old"] = {"id": "old", "symbol": "BTC-PERP", "status": "NEW", "orderType": "STOP_LOSS",
                          "isBuy": False, "size": "0.1", "limitPrice": "50000"}
    r = Runner(c, fake, mode="live")
    r.setup()
    assert fake.orders["old"]["status"] == "CANCELLED"
    assert fake.leverage["BTC-PERP"] == 5
    t = r.engine.risk.t
    assert t.balance == 9800.0 and t.equity_floor == 9000.0


def test_paper_step_feeds_completed_bars_only(tmp_path):
    c = run_cfg()
    c["live"]["state_file"] = str(tmp_path / "s.json")
    c["live"]["journal_file"] = str(tmp_path / "t.csv")
    fake = FakeVest()
    fake.bars["BTC-PERP"] = flat_bars(T0, 30, 60000.0)
    now = [T0 + timedelta(minutes=29, seconds=30)]  # the 12:29 bar is still forming
    r = Runner(c, fake, mode="paper", now_fn=lambda: now[0])
    r.setup()
    r.warmup()
    r.seed_today()
    assert r.last_ts["BTC-PERP"] == T0 + timedelta(minutes=28)
    fake.bars["BTC-PERP"] = flat_bars(T0, 32, 60000.0)
    now[0] = T0 + timedelta(minutes=31, seconds=5)
    seen = []
    orig = r.engine.on_bar
    r.engine.on_bar = lambda sym, b: (seen.append(b.ts), orig(sym, b))
    r.step()
    assert seen == [T0 + timedelta(minutes=29), T0 + timedelta(minutes=30)]
    assert r.engine.spread_bps["BTC-PERP"] == pytest.approx(1 / 60000 * 1e4)  # REST depth fallback


def test_selftest_passes_on_fake_exchange():
    lines = []
    assert run_selftest(FakeVest(), "BTC-PERP", out=lines.append, sleep=lambda s: None)
    assert lines[-1] == "SELF-TEST PASSED"


def test_selftest_reports_safety_flatten_when_stop_rejected():
    fake = FakeVest()
    fake.reject = {"STOP_LOSS"}
    lines = []
    assert not run_selftest(fake, "BTC-PERP", out=lines.append, sleep=lambda s: None)
    assert "BTC-PERP" not in fake.positions


def test_live_runner_full_day_against_fake_exchange(tmp_path):
    """Drive the live runner minute by minute through a synthetic day. The fake
    exchange triggers stops/targets as its price moves. At the end the books must
    match the exchange and nothing may be left open."""
    import csv

    from vest_scalper.data import generate_synthetic

    c = run_cfg(rules_verified=True, starting_balance=10000.0, profit_target=100000.0,
                daily_loss_limit=None, max_drawdown=5000.0)
    c["live"].update(state_file=str(tmp_path / "s.json"), journal_file=str(tmp_path / "t.csv"))
    c["strategies"]["enabled"] = ["ema_pullback", "bb_reversion", "squeeze_breakout"]
    c["risk"].update(min_reward_cost_ratio=0, max_spread_bps=0, max_trades_per_day=1000,
                     max_consecutive_losses=0, max_daily_loss=5000, daily_profit_cap=None)
    bars = generate_synthetic(T0, 2, seed=21)
    fake = FakeVest(price=bars[0].open, balance=10000.0)
    warm, rest = bars[:500], bars[500:]
    fake.bars["BTC-PERP"] = list(warm)
    clock = [warm[-1].ts + timedelta(minutes=1, seconds=5)]
    mono = [0.0]  # simulated wall time, so the account cache refreshes as it would live
    r = Runner(c, fake, mode="live", now_fn=lambda: clock[0], mono_fn=lambda: mono[0])
    r.setup()
    r.warmup()
    r.seed_today()
    for b in rest:
        for px in (b.open, b.low, b.high, b.close):  # walk the bar so resting orders trigger
            fake.move("BTC-PERP", px)
            mono[0] += 15.0
            r.prices["BTC-PERP"] = px
            r.engine.heartbeat(b.ts + timedelta(seconds=30), dict(r.prices))
        fake.bars["BTC-PERP"].append(b)
        clock[0] = b.ts + timedelta(minutes=1, seconds=5)
        r.step()
    r.shutdown()
    eng = r.engine
    assert len(eng.trades) >= 5, "expected the strategies to trade on two synthetic days"
    assert "BTC-PERP" not in fake.positions
    assert not fake.open_orders("BTC-PERP")
    assert r.journal.path.parent == tmp_path  # per-account file next to the configured one
    with r.journal.path.open() as fh:
        assert sum(1 for _ in csv.DictReader(fh)) == len(eng.trades)
    # Every exit is booked at the exchange's actual fill: the journal's P&L alone adds up
    # to Vest's balance change (independent of the periodic balance reconcile), and
    # stops/targets are recognised as such.
    assert 10000.0 + sum(t.net_pnl for t in eng.trades) == pytest.approx(fake.balance, abs=0.05)
    assert eng.risk.t.balance == pytest.approx(fake.balance, abs=0.05)
    reasons = {t.exit_reason for t in eng.trades}
    assert reasons & {"stop", "target"}, reasons


def test_flatten_books_stop_fill_that_happened_between_polls():
    """If the stop fills on Vest before the bot notices, a later flatten (time stop,
    news, kill-switch) must book the trade at the stop's fill, labelled 'stop'."""
    fake = FakeVest(price=60000.0)
    b = broker(fake, position_poll_seconds=3600.0)  # the bot has not polled since entry
    b.acct.ttl = 3600.0
    assert b.submit_entry(long_signal(), 0.1, Bracket(300.0, 600.0), T0, risk_dollars=36.0)
    fake.move("BTC-PERP", 59650.0)  # gaps through the stop at 59700
    closed = b.flatten("time stop", 59650.0, T0 + timedelta(minutes=45))
    assert len(closed) == 1
    t = closed[0]
    assert t.exit_reason == "stop"
    assert t.exit_price == pytest.approx(59650.0)
    assert not fake.open_orders("BTC-PERP")
