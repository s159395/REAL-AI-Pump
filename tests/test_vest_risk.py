"""Prop rule tracking and risk manager tests."""

from datetime import date, timedelta

import pytest

from tests.vest_helpers import BTC, T0
from vest_scalper.config import DEFAULTS
from vest_scalper.models import Side, Signal, TradeRecord
from vest_scalper.risk import ACTIVE, FAILED, PASSED, PropTracker, RiskManager

D1 = date(2026, 9, 1)


def rules(**kw):
    r = dict(DEFAULTS["prop"])
    r.update(kw)
    return r


def trade(net, t=T0):
    return TradeRecord("BTC-PERP", "x", Side.LONG, 0.01, t, 60000, t, 60000, net, 0.0, "target", initial_risk=25)


def sig(entry=60000.0, stop=59800.0, target=60400.0, side=Side.LONG):
    return Signal("BTC-PERP", side, entry, stop, target, "x", "", T0)


def test_static_floor_breach_on_unrealized():
    t = PropTracker(rules(starting_balance=10000, max_drawdown=1000, daily_loss_limit=None))
    t.start_day(D1)
    t.mark(-999.0)
    assert t.status == ACTIVE
    t.mark(-1000.0)
    assert t.status == FAILED and "drawdown" in t.s.status_reason


def test_static_floor_never_moves_up():
    t = PropTracker(rules(starting_balance=10000, max_drawdown=1000, daily_loss_limit=None, profit_target=0))
    t.start_day(D1)
    t.record_trade(500)
    assert t.equity_floor == 9000


def test_trailing_floor_follows_equity_and_locks_at_start():
    t = PropTracker(rules(starting_balance=10000, max_drawdown=1000, drawdown_type="trailing",
                          daily_loss_limit=None, profit_target=0))
    t.start_day(D1)
    t.mark(0, 400)
    assert t.equity_floor == 9400
    t.record_trade(2000)
    assert t.equity_floor == 10000  # locked at the starting balance


def test_daily_loss_limit_fail_and_basis_higher():
    t = PropTracker(rules(starting_balance=10000, max_drawdown=2000, daily_loss_limit=300))
    t.start_day(D1, equity=10200)  # opened the day with +200 unrealized
    assert t.daily_floor() == 9900  # max(balance, equity) - 300
    t.mark(-99)
    assert t.status == ACTIVE
    t.mark(-100)
    assert t.status == FAILED and "daily loss" in t.s.status_reason


def test_daily_loss_limit_lock_mode_resets_next_day():
    t = PropTracker(rules(starting_balance=10000, max_drawdown=2000, daily_loss_limit=300,
                          daily_loss_breach="lock", daily_loss_basis="balance"))
    t.start_day(D1)
    t.record_trade(-300)
    assert t.status == ACTIVE and t.s.day_locked
    t.start_day(D1 + timedelta(days=1))
    assert not t.s.day_locked and t.daily_floor() == 9400


def test_pass_needs_target_and_consistency():
    t = PropTracker(rules(starting_balance=10000, profit_target=500, consistency_pct=0.5, daily_loss_limit=None))
    t.start_day(D1)
    t.record_trade(600)
    assert t.status == ACTIVE  # one day = 100% of profit
    t.start_day(D1 + timedelta(days=1))
    t.record_trade(500)
    assert t.status == ACTIVE  # best day 600 is not < 50% of 1100
    t.start_day(D1 + timedelta(days=2))
    t.record_trade(400)
    assert t.status == PASSED  # 600 < 50% of 1500


def test_disabled_prop_never_fails():
    t = PropTracker(rules(enabled=False))
    t.start_day(D1)
    t.mark(-50000)
    assert t.status == ACTIVE and t.equity_floor == float("-inf")


def rm(prop=None, **risk):
    r = dict(DEFAULTS["risk"])
    r.update(risk)
    t = PropTracker(prop or rules(starting_balance=10000, max_drawdown=1000, daily_loss_limit=500,
                                  profit_target=10000))
    t.start_day(D1)
    return RiskManager(r, t, cost_bps_per_side=2.0)


def test_size_includes_costs_and_floors_to_lot():
    r = rm(risk_per_trade=25)
    size, risk, why = r.size_for(sig(), BTC)
    per = 200 + 60000 * 2 * (0.0005 + 0.0002)  # stop distance + round-trip costs per BTC
    assert size == BTC.floor_size(25 / per) and size > 0
    assert risk == pytest.approx(size * per) and risk <= 25


def test_size_capped_by_leverage():
    r = rm(risk_per_trade=1000, max_leverage=2.0, max_daily_loss=5000, floor_buffer=0)
    size, _, _ = r.size_for(sig(stop=59990.0, target=60100.0), BTC, equity=10000)
    assert size * 60000 <= 2 * 10000 + 1e-6


def test_size_zero_when_budget_below_one_lot():
    r = rm(risk_per_trade=0.01)
    size, _, why = r.size_for(sig(), BTC)
    assert size == 0 and "exceeds budget" in why


def test_budget_respects_floor_and_daily_limits():
    r = rm(prop=rules(starting_balance=10000, max_drawdown=1000, daily_loss_limit=None, profit_target=0),
           risk_per_trade=500, max_daily_loss=10000, floor_buffer=100)
    r.t.s.balance = 9150  # 150 above the floor
    assert r.risk_budget() == pytest.approx(50)  # 150 - 100 buffer
    r2 = rm(risk_per_trade=500, max_daily_loss=10000, floor_buffer=0, dll_buffer=25)
    r2.t.record_trade(-400)  # 100 left before the prop daily limit
    assert r2.risk_budget() == pytest.approx(75)


def test_reward_must_cover_costs():
    r = rm(min_reward_cost_ratio=3.0)
    cost = 60000 * 2 * (0.0005 + 0.0002)  # 84
    ok, _ = r.reward_covers_costs(sig(target=60000 + 3 * cost + 1), BTC)
    bad, why = r.reward_covers_costs(sig(target=60000 + 3 * cost - 1), BTC)
    assert ok and not bad and "round-trip" in why


def test_gates_consecutive_losses_cooldown_and_positions():
    r = rm(max_consecutive_losses=2, cooldown_after_loss_minutes=10, max_open_positions=1)
    assert r.can_open(T0)[0]
    assert not r.can_open(T0, open_positions=1)[0]
    r.on_trade_closed(trade(-10, T0))
    ok, why = r.can_open(T0 + timedelta(minutes=5))
    assert not ok and "cooling down" in why
    assert r.can_open(T0 + timedelta(minutes=11))[0]
    r.on_trade_closed(trade(-10, T0))
    ok, why = r.can_open(T0 + timedelta(hours=1))
    assert not ok and "consecutive" in why


def test_daily_profit_cap_locks_day():
    r = rm(daily_profit_cap=100)
    r.on_trade_closed(trade(120))
    ok, why = r.can_open(T0)
    assert not ok and "profit cap" in why


def test_stops_after_pass():
    r = rm(prop=rules(starting_balance=10000, profit_target=50, daily_loss_limit=None))
    r.on_trade_closed(trade(60))
    assert r.t.status == PASSED
    assert not r.can_open(T0)[0]


def test_must_flatten_near_floor():
    r = rm(prop=rules(starting_balance=10000, max_drawdown=1000, daily_loss_limit=None), emergency_buffer=25,
           max_daily_loss=10000)
    assert r.must_flatten(-900) is None
    assert "drawdown floor" in r.must_flatten(-976)


def test_counters_survive_restart_same_day_only():
    r = rm()
    r.on_entry()
    r.on_trade_closed(trade(-5, T0))
    saved = r.export_counters()
    r2 = rm()
    r2.restore_counters(saved)
    assert r2.trades_today == 1 and r2.consec_losses == 1
    r3 = rm()
    r3.t.start_day(D1 + timedelta(days=1))
    r3.restore_counters(saved)
    assert r3.trades_today == 0


def test_config_warnings_catch_unusable_settings():
    import copy

    from vest_scalper.config import config_warnings

    c = copy.deepcopy(DEFAULTS)
    assert config_warnings(c) == []
    c["prop"]["max_drawdown"] = 50
    assert any("never open a trade" in w for w in config_warnings(c))
    c = copy.deepcopy(DEFAULTS)
    c["risk"]["max_daily_loss"] = 600
    assert any("inside the prop limit" in w for w in config_warnings(c))
