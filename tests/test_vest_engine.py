"""Engine, simulated fills, strategies and backtest tests."""

import copy
from datetime import timedelta

import pytest

from tests.vest_helpers import BTC, ETH, T0, bar, flat_bars
from vest_scalper.backtest import build_engine, run_continuous, run_prop_simulation
from vest_scalper.broker.sim import SimBroker
from vest_scalper.config import DEFAULTS
from vest_scalper.data import generate_synthetic
from vest_scalper.engine import BarAggregator
from vest_scalper.models import Bracket, Side, Signal
from vest_scalper.sessions import Clock
from vest_scalper.strategies import REGISTRY, build_strategies
from vest_scalper.strategies.base import Strategy


def cfg(**over):
    c = copy.deepcopy(DEFAULTS)
    for k, v in over.items():
        c[k].update(v)
    return c


class OneShot(Strategy):
    """Emits one prepared signal on the first bar it sees while flat."""

    name = "oneshot"

    def __init__(self, params, market, clock, side=Side.LONG, stop_bps=50, r=2.0):
        super().__init__({"timeframe": 1, "min_stop_bps": 1, "max_stop_bps": 1000}, market, clock)
        self.side, self.stop_bps, self.r, self.fired = side, stop_bps, r, False

    def update(self, bar):
        pass

    def evaluate(self, bar, ctx):
        if self.fired:
            return None
        self.fired = True
        d = bar.close * self.stop_bps / 1e4
        s = self.side.sign
        return self.make_signal(self.side, bar.close, bar.close - s * d, bar.close + s * self.r * d, "test", ctx)


def engine_with(strats, markets=None, c=None):
    c = c or cfg(risk={"max_spread_bps": 0, "min_reward_cost_ratio": 0}, management={"time_stop_minutes": 0})
    markets = markets or {"BTC-PERP": BTC}
    eng = build_engine(c, markets, prop_enabled=False)
    eng.strategies = strats
    eng.aggs = {(sym, s.name): BarAggregator(s.timeframe) for sym, ss in strats.items() for s in ss}
    return eng


# ---- aggregation / fills -------------------------------------------------------
def test_bar_aggregator_aligns_to_utc_buckets():
    agg = BarAggregator(3)
    out = []
    for b in flat_bars(T0 + timedelta(minutes=1), 7, 100):  # 12:01 .. 12:07
        out += agg.add(b)
    # 12:01-12:02 finish the 12:00 bucket (emitted at 12:02), then 12:03-12:05
    assert [b.ts.minute for b in out] == [0, 3]


def test_sim_entry_next_open_with_costs_and_fees():
    sb = SimBroker(BTC, slippage_bps=1, half_spread_bps=1)
    sig = Signal("BTC-PERP", Side.LONG, 60000, 59700, 60600, "t", "", T0)
    sb.submit_entry(sig, 0.1, Bracket(300, 600), T0, risk_dollars=40)
    sb.process_bar(bar(T0 + timedelta(minutes=1), 60010, 60050, 59990, 60020))
    p = sb.position
    assert p.entry_price == pytest.approx(60010 * 1.0002)
    assert p.stop_price == BTC.round_price(p.entry_price - 300)
    assert p.entry_fee == pytest.approx(0.0005 * p.entry_price * 0.1)


def test_sim_stop_assumed_first_when_bar_hits_both():
    sb = SimBroker(BTC, slippage_bps=0, half_spread_bps=0)
    sb.submit_entry(Signal("BTC-PERP", Side.LONG, 60000, 59700, 60600, "t", "", T0), 0.1, Bracket(300, 600), T0)
    sb.process_bar(bar(T0, 60000, 60000, 60000, 60000))
    trades = sb.process_bar(bar(T0 + timedelta(minutes=1), 60000, 60700, 59600, 60000))
    assert trades[0].exit_reason == "stop" and trades[0].exit_price == pytest.approx(59700)
    assert trades[0].fees == pytest.approx(0.0005 * 0.1 * (60000 + 59700))


def test_sim_gap_through_stop_fills_at_open():
    sb = SimBroker(BTC, slippage_bps=0, half_spread_bps=0)
    sb.submit_entry(Signal("BTC-PERP", Side.SHORT, 60000, 60300, 59400, "t", "", T0), 0.1, Bracket(300, 600), T0)
    sb.process_bar(bar(T0, 60000, 60000, 60000, 60000))
    trades = sb.process_bar(bar(T0 + timedelta(minutes=1), 60500, 60600, 60400, 60450))
    assert trades[0].exit_reason == "stop" and trades[0].exit_price == 60500


# ---- engine ---------------------------------------------------------------------------
def test_engine_entry_to_target_books_trade():
    clock = Clock()
    eng = engine_with({"BTC-PERP": [OneShot({}, BTC, clock, stop_bps=50, r=2.0)]})
    start_bal = eng.risk.t.balance
    eng.on_bar("BTC-PERP", bar(T0, 60000, 60010, 59990, 60000))  # signal
    eng.on_bar("BTC-PERP", bar(T0 + timedelta(minutes=1), 60000, 60010, 59990, 60000))  # fill
    assert eng.brokers["BTC-PERP"].position is not None
    eng.on_bar("BTC-PERP", bar(T0 + timedelta(minutes=2), 60000, 60700, 59990, 60650))  # target 60600
    assert len(eng.trades) == 1
    t = eng.trades[0]
    assert t.exit_reason == "target" and t.net_pnl > 0
    assert eng.risk.t.balance == pytest.approx(start_bal + t.net_pnl)
    assert t.r_multiple == pytest.approx(t.net_pnl / t.initial_risk)


def test_breakeven_stop_covers_fees():
    clock = Clock()
    c = cfg(risk={"max_spread_bps": 0, "min_reward_cost_ratio": 0},
            management={"time_stop_minutes": 0, "breakeven_at_r": 1.0})
    eng = engine_with({"BTC-PERP": [OneShot({}, BTC, clock, stop_bps=50, r=3.0)]}, c=c)
    eng.on_bar("BTC-PERP", bar(T0, 60000, 60010, 59990, 60000))
    eng.on_bar("BTC-PERP", bar(T0 + timedelta(minutes=1), 60000, 60010, 59990, 60000))
    pos = eng.brokers["BTC-PERP"].position
    eng.on_bar("BTC-PERP", bar(T0 + timedelta(minutes=2), 60000, 60320, 60000, 60310))  # +1R
    assert pos.moved_to_breakeven
    assert pos.stop_price > pos.entry_price + pos.entry_price * 2 * 0.0005


def test_time_stop_closes_trade():
    clock = Clock()
    c = cfg(risk={"max_spread_bps": 0, "min_reward_cost_ratio": 0}, management={"time_stop_minutes": 5})
    eng = engine_with({"BTC-PERP": [OneShot({}, BTC, clock)]}, c=c)
    for b in flat_bars(T0, 10, 60000):
        eng.on_bar("BTC-PERP", b)
    assert eng.trades and eng.trades[0].exit_reason == "time stop"


def test_spread_guard_skips_entry():
    clock = Clock()
    c = cfg(risk={"max_spread_bps": 5, "min_reward_cost_ratio": 0}, management={"time_stop_minutes": 0})
    eng = engine_with({"BTC-PERP": [OneShot({}, BTC, clock)]}, c=c)
    eng.spread_bps["BTC-PERP"] = 9.0
    eng.on_bar("BTC-PERP", bar(T0, 60000, 60010, 59990, 60000))
    assert eng.brokers["BTC-PERP"].is_flat
    assert any("spread" in e.message for e in eng.events if e.kind == "skip")


def test_shared_risk_limits_open_positions_across_markets():
    clock = Clock()
    eng = engine_with({"BTC-PERP": [OneShot({}, BTC, clock)], "ETH-PERP": [OneShot({}, ETH, clock)]},
                      markets={"BTC-PERP": BTC, "ETH-PERP": ETH})
    eng.on_bar("BTC-PERP", bar(T0, 60000, 60010, 59990, 60000))
    eng.on_bar("ETH-PERP", bar(T0, 3000, 3001, 2999, 3000))
    assert not eng.brokers["BTC-PERP"].is_flat
    assert eng.brokers["ETH-PERP"].is_flat  # max_open_positions = 1


def test_day_rolls_at_reset_time():
    c = cfg(prop={"day_reset_time": "17:00", "day_reset_timezone": "America/New_York"})
    clock = Clock.from_config(c["session"], c["prop"])
    t = T0.replace(hour=20, minute=59)  # 16:59 New York
    assert clock.trading_day(t) == t.date() - timedelta(days=1)
    assert clock.trading_day(t + timedelta(minutes=1)) == t.date()


def test_news_blackout_blocks_and_flattens():
    c = cfg(session={"blackouts": [{"time": "12:30-12:45", "flatten": True, "label": "CPI"}]})
    clock = Clock.from_config(c["session"], c["prop"])
    assert not clock.can_enter(T0.replace(minute=35))[0]
    assert clock.must_flatten_for_news(T0.replace(minute=35)).label == "CPI"
    assert clock.can_enter(T0.replace(minute=50))[0]


# ---- strategies -----------------------------------------------------------------------
@pytest.mark.parametrize("name", sorted(REGISTRY))
def test_strategies_emit_well_formed_signals_on_synthetic(name):
    c = cfg()
    c["strategies"]["enabled"] = [name]
    clock = Clock()
    strat = build_strategies(c, BTC, clock)[0]
    agg = BarAggregator(strat.timeframe)
    from vest_scalper.strategies.base import StrategyContext
    sigs = []
    for b in generate_synthetic(T0, 6, seed=11):
        for htf in agg.add(b):
            ctx = StrategyContext(htf.ts + timedelta(minutes=strat.timeframe), clock.trading_day(htf.ts), True, 0)
            s = strat.on_bar(htf, ctx)
            if s:
                sigs.append(s)
    assert sigs, f"{name} produced no signals on 6 days of synthetic data"
    for s in sigs:
        if s.side is Side.LONG:
            assert s.stop < s.entry_ref < s.target
        else:
            assert s.target < s.entry_ref < s.stop
        bps = s.risk_per_unit / s.entry_ref * 1e4
        assert strat.min_stop_bps - 1 <= bps <= strat.max_stop_bps + 1


# ---- backtests ------------------------------------------------------------------------
def test_continuous_and_prop_simulation_run():
    streams = {"BTC-PERP": generate_synthetic(T0, 4, seed=5), "ETH-PERP": generate_synthetic(T0, 4, 3000, seed=6)}
    markets = {"BTC-PERP": BTC, "ETH-PERP": ETH}
    c = cfg()
    res = run_continuous(c, streams, markets)
    assert res.stats.trades == len(res.trades) > 0
    assert res.stats.fees > 0
    c["prop"].update(profit_target=1.0, max_drawdown=300.0, daily_loss_limit=None)
    results = run_prop_simulation(c, streams, markets, step=1, max_days=4)
    assert len(results) >= 4
    assert all(r.outcome in ("passed", "failed", "timeout") for r in results)
    assert any(r.outcome != "timeout" for r in results)
