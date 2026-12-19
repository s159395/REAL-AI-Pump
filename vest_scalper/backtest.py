"""Backtesting: a continuous run plus a rolling prop-evaluation simulation.

* ``run_continuous`` trades every bar of the data once and reports trade stats.
* ``run_prop_simulation`` starts a fresh evaluation on every day of the data and
  runs it until it passes, fails or runs out of days. The pass rate is the
  number to optimise, because it is what an evaluation actually pays for.
"""

from __future__ import annotations

import csv
import math
import statistics
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Callable, Optional

from .broker.base import Broker
from .broker.sim import SimBroker
from .data import merge_streams
from .engine import TradingEngine
from .models import Bar, Market, TradeRecord
from .risk import ACTIVE, FAILED, PASSED, PropTracker, RiskManager
from .sessions import Clock
from .strategies import build_strategies


def market_from_config(cfg: dict, symbol: str) -> Market:
    mc = cfg.get("markets", {})
    spec = dict(mc.get("default_spec", {}))
    spec.update((mc.get("specs", {}) or {}).get(symbol, {}) or {})
    return Market(
        symbol=symbol,
        price_decimals=int(spec.get("price_decimals", 2)),
        size_decimals=int(spec.get("size_decimals", 3)),
        taker_fee=float(spec.get("taker_fee", 0.0005)),
        init_margin_ratio=float(spec.get("init_margin_ratio", 0.05)),
        asset=str(spec.get("asset", "crypto")),
    )


def cost_bps(cfg: dict) -> float:
    bt = cfg.get("backtest", {})
    return float(bt.get("slippage_bps", 1.0)) + float(bt.get("half_spread_bps", 1.0))


def sim_broker(cfg: dict, market: Market) -> SimBroker:
    bt = cfg.get("backtest", {})
    return SimBroker(market, taker_fee=bt.get("taker_fee"), slippage_bps=float(bt.get("slippage_bps", 1.0)),
                     half_spread_bps=float(bt.get("half_spread_bps", 1.0)))


def build_engine(cfg: dict, markets: dict[str, Market], brokers: Optional[dict[str, Broker]] = None,
                 tracker: Optional[PropTracker] = None, prop_enabled: Optional[bool] = None) -> TradingEngine:
    prop = dict(cfg.get("prop", {}))
    if prop_enabled is not None:
        prop["enabled"] = prop_enabled
    clock = Clock.from_config(cfg.get("session", {}), prop)
    tracker = tracker or PropTracker(prop)
    risk = RiskManager(cfg.get("risk", {}), tracker, cost_bps_per_side=cost_bps(cfg))
    if brokers is None:
        brokers = {sym: sim_broker(cfg, m) for sym, m in markets.items()}
    strategies = {sym: build_strategies(cfg, m, clock) for sym, m in markets.items()}
    return TradingEngine(cfg, markets, clock, strategies, risk, brokers)


# ---------------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------------
@dataclass
class Stats:
    trades: int
    wins: int
    losses: int
    win_rate: float
    gross_profit: float
    gross_loss: float
    net: float
    fees: float
    profit_factor: float
    expectancy: float
    avg_r: float
    max_drawdown: float
    best_day: float
    worst_day: float
    days: int
    trading_days: int
    avg_hold_min: float
    by_strategy: dict
    by_symbol: dict
    by_exit: dict


def _group(trades: list[TradeRecord], key: Callable[[TradeRecord], str]) -> dict:
    g: dict = defaultdict(list)
    for t in trades:
        g[key(t)].append(t)
    out = {}
    for k, ts in sorted(g.items()):
        wins = [t for t in ts if t.net_pnl > 0]
        out[k] = {
            "trades": len(ts),
            "win_rate": len(wins) / len(ts) if ts else 0.0,
            "net": sum(t.net_pnl for t in ts),
            "avg_r": statistics.fmean(t.r_multiple for t in ts) if ts else 0.0,
        }
    return out


def compute_stats(trades: list[TradeRecord], day_pnls: dict[date, float]) -> Stats:
    wins = [t for t in trades if t.net_pnl > 0]
    losses = [t for t in trades if t.net_pnl <= 0]
    gp = sum(t.net_pnl for t in wins)
    gl = -sum(t.net_pnl for t in losses)
    net = gp - gl
    equity = peak = dd = 0.0
    for t in trades:
        equity += t.net_pnl
        peak = max(peak, equity)
        dd = max(dd, peak - equity)
    days = list(day_pnls.values())
    n = len(trades)
    return Stats(
        trades=n,
        wins=len(wins),
        losses=len(losses),
        win_rate=len(wins) / n if n else 0.0,
        gross_profit=gp,
        gross_loss=gl,
        net=net,
        fees=sum(t.fees for t in trades),
        profit_factor=(gp / gl) if gl > 0 else (math.inf if gp > 0 else 0.0),
        expectancy=net / n if n else 0.0,
        avg_r=statistics.fmean(t.r_multiple for t in trades) if trades else 0.0,
        max_drawdown=dd,
        best_day=max(days) if days else 0.0,
        worst_day=min(days) if days else 0.0,
        days=len(day_pnls),
        trading_days=len({t.trading_day for t in trades}),
        avg_hold_min=statistics.fmean(t.hold_minutes for t in trades) if trades else 0.0,
        by_strategy=_group(trades, lambda t: t.strategy),
        by_symbol=_group(trades, lambda t: t.symbol),
        by_exit=_group(trades, lambda t: t.exit_reason),
    )


def format_stats(s: Stats) -> str:
    pf = "inf" if math.isinf(s.profit_factor) else f"{s.profit_factor:.2f}"
    lines = [
        "=== Continuous backtest ===",
        f"Trades          : {s.trades}  ({s.wins} W / {s.losses} L, win rate {s.win_rate:.1%})",
        f"Net P&L         : {s.net:+,.2f}  (after {s.fees:,.2f} fees)",
        f"Profit factor   : {pf}",
        f"Expectancy      : {s.expectancy:+,.2f} per trade, {s.avg_r:+.2f}R average",
        f"Max drawdown    : {s.max_drawdown:,.2f} (closed trades)",
        f"Best / worst day: {s.best_day:+,.2f} / {s.worst_day:+,.2f}",
        f"Days            : {s.days} in data, {s.trading_days} with trades",
        f"Avg hold        : {s.avg_hold_min:.1f} min",
    ]
    for title, grp in (("By strategy", s.by_strategy), ("By symbol", s.by_symbol), ("By exit", s.by_exit)):
        if grp:
            lines.append(f"{title}:")
            for k, v in grp.items():
                lines.append(f"  {k:18s} {v['trades']:5d} trades  win {v['win_rate']:6.1%}  "
                             f"net {v['net']:+11,.2f}  avg {v['avg_r']:+.2f}R")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------
@dataclass
class ContinuousResult:
    trades: list[TradeRecord]
    stats: Stats
    engine: TradingEngine


def run_continuous(cfg: dict, streams: dict[str, list[Bar]], markets: dict[str, Market]) -> ContinuousResult:
    """One pass over the data. Prop limits are not enforced, so every signal is
    taken and the numbers describe the strategies, not one evaluation's path."""
    eng = build_engine(cfg, markets, prop_enabled=False)
    for sym, bar in merge_streams(streams):
        eng.on_bar(sym, bar)
    eng.finish()
    day_pnls = {d.day: d.pnl for d in eng.days}
    return ContinuousResult(eng.trades, compute_stats(eng.trades, day_pnls), eng)


@dataclass
class PropResult:
    start_day: date
    outcome: str  # "passed", "failed", "timeout"
    days: int
    final_profit: float
    reason: str


def run_prop_simulation(cfg: dict, streams: dict[str, list[Bar]], markets: dict[str, Market],
                        step: int = 0, max_days: int = 30,
                        progress: Optional[Callable[[int, int], None]] = None) -> list[PropResult]:
    events = merge_streams(streams)
    if not events:
        return []
    clock = Clock.from_config(cfg.get("session", {}), cfg.get("prop", {}))
    day_index: dict[date, int] = {}
    days_order: list[date] = []
    for i, (_, b) in enumerate(events):
        d = clock.trading_day(b.ts)
        if d not in day_index:
            day_index[d] = i
            days_order.append(d)
    if step <= 0:  # automatic: about 60 evaluation starts, so long data stays quick
        step = max(1, len(days_order) // 60)
    starts = days_order[::step]
    results: list[PropResult] = []
    for n, start in enumerate(starts):
        if progress:
            progress(n + 1, len(starts))
        eng = build_engine(cfg, markets, prop_enabled=True)
        t = eng.risk.t
        allowed = set(days_order[days_order.index(start):days_order.index(start) + max_days])
        last_day = start
        for sym, bar in events[day_index[start]:]:
            d = clock.trading_day(bar.ts)
            if d not in allowed:
                break
            last_day = d
            eng.on_bar(sym, bar)
            if t.status != ACTIVE:
                break
        eng.finish()
        used = days_order.index(last_day) - days_order.index(start) + 1
        if t.status == PASSED:
            outcome = "passed"
        elif t.status == FAILED:
            outcome = "failed"
        else:
            outcome = "timeout"
        results.append(PropResult(start, outcome, used, t.total_profit, t.s.status_reason))
    return results


def format_prop(results: list[PropResult], max_days: int) -> str:
    if not results:
        return "=== Prop evaluation simulation ===\nNo results (not enough data)."
    n = len(results)
    passed = [r for r in results if r.outcome == "passed"]
    failed = [r for r in results if r.outcome == "failed"]
    timeout = [r for r in results if r.outcome == "timeout"]
    lines = [
        "=== Prop evaluation simulation ===",
        f"Attempts        : {n} (a fresh evaluation started on each day, up to {max_days} days each)",
        f"Passed          : {len(passed)} ({len(passed) / n:.1%})"
        + (f", median {statistics.median(r.days for r in passed):.0f} days to pass" if passed else ""),
        f"Failed          : {len(failed)} ({len(failed) / n:.1%})",
        f"Ran out of days : {len(timeout)} ({len(timeout) / n:.1%})",
    ]
    reasons: dict = defaultdict(int)
    for r in failed:
        reasons[r.reason.split(":")[0]] += 1
    for k, v in reasons.items():
        lines.append(f"  failed by {k}: {v}")
    if timeout and len(timeout) == n:
        lines.append("Note: no attempt finished. The data may be shorter than one evaluation needs.")
    return "\n".join(lines)


def write_trades_csv(trades: list[TradeRecord], path: str | Path) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["trading_day", "symbol", "strategy", "side", "size", "entry_time", "entry_price",
                    "exit_time", "exit_price", "gross_pnl", "fees", "net_pnl", "r_multiple", "exit_reason",
                    "reason"])
        for t in trades:
            w.writerow([t.trading_day, t.symbol, t.strategy, t.side.name, f"{t.size:.8g}", t.entry_time.isoformat(),
                        f"{t.entry_price:.8g}", t.exit_time.isoformat(), f"{t.exit_price:.8g}",
                        f"{t.gross_pnl:.2f}", f"{t.fees:.2f}", f"{t.net_pnl:.2f}", f"{t.r_multiple:.2f}",
                        t.exit_reason, t.reason])
