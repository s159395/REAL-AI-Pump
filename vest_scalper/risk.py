"""Prop-account rule tracking and the bot's own risk manager.

PropTracker mirrors a prop evaluation's rules (profit target, static or
trailing drawdown floor, daily loss limit, optional consistency rule) so the
bot always knows how far it is from passing or failing. With ``prop.enabled:
false`` it only keeps the books (personal account).

RiskManager decides *whether* a trade may be opened and *how big*, so that a
full stop-out, fees and slippage included, can never breach the floor, the
prop daily limit or the bot's own (tighter) daily limit.
"""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

from .models import Market, Signal, TradeRecord

ACTIVE, PASSED, FAILED = "active", "passed", "failed"
INF = math.inf


@dataclass
class PropState:
    balance: float
    start_balance: float
    floor: Optional[float]  # None = no drawdown floor
    peak_equity: float
    peak_balance: float
    day_start_balance: float
    day_start_equity: float
    current_day: Optional[str] = None
    daily_pnl: dict = field(default_factory=dict)  # "YYYY-MM-DD" -> realized net P&L
    day_locked: bool = False
    status: str = ACTIVE
    status_reason: str = ""
    bot: dict = field(default_factory=dict)  # the bot's own counters, so a restart keeps them

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2, sort_keys=True)

    @staticmethod
    def from_json(text: str) -> "PropState":
        return PropState(**json.loads(text))


class PropTracker:
    def __init__(self, rules: dict, state: Optional[PropState] = None):
        r = rules or {}
        self.enabled = bool(r.get("enabled", True))
        self.target = float(r.get("profit_target") or 0.0)
        self.max_dd = float(r.get("max_drawdown") or 0.0)
        self.trailing = str(r.get("drawdown_type", "static")).lower() == "trailing"
        self.lock_at_start = bool(r.get("trailing_locks_at_start", True))
        dll = r.get("daily_loss_limit")
        self.dll: Optional[float] = float(dll) if dll else None
        self.basis = str(r.get("daily_loss_basis", "higher")).lower()
        self.dll_breach = str(r.get("daily_loss_breach", "fail")).lower()  # "fail" or "lock"
        self.consistency = float(r.get("consistency_pct") or 0.0)
        self.min_days = int(r.get("min_trading_days") or 0)
        start = float(r.get("starting_balance", 10000.0))
        if state is None:
            state = PropState(
                balance=start, start_balance=start,
                floor=(start - self.max_dd) if self.max_dd > 0 else None,
                peak_equity=start, peak_balance=start,
                day_start_balance=start, day_start_equity=start,
            )
        self.s = state

    # ---- persistence ---------------------------------------------------
    def save(self, path: str | Path) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(self.s.to_json(), encoding="utf-8")
        tmp.replace(p)

    @staticmethod
    def load_state(path: str | Path) -> Optional[PropState]:
        p = Path(path)
        if not p.exists():
            return None
        return PropState.from_json(p.read_text(encoding="utf-8"))

    # ---- views ----------------------------------------------------------
    @property
    def balance(self) -> float:
        return self.s.balance

    @property
    def start(self) -> float:
        return self.s.start_balance

    @property
    def status(self) -> str:
        return self.s.status

    @property
    def total_profit(self) -> float:
        return self.s.balance - self.s.start_balance

    @property
    def equity_floor(self) -> float:
        if not self.enabled or self.s.floor is None:
            return -INF
        return self.s.floor

    def daily_floor(self) -> float:
        """Equity at which the prop daily loss limit is hit today."""
        if not self.enabled or self.dll is None:
            return -INF
        b, e = self.s.day_start_balance, self.s.day_start_equity
        base = b if self.basis == "balance" else e if self.basis == "equity" else max(b, e)
        return base - self.dll

    def day_pnl(self) -> float:
        if self.s.current_day is None:
            return 0.0
        return float(self.s.daily_pnl.get(self.s.current_day, 0.0))

    @property
    def trading_days(self) -> int:
        return sum(1 for k in self.s.daily_pnl if k[:1].isdigit())

    @property
    def best_day(self) -> float:
        vals = list(self.s.daily_pnl.values())
        return max(vals) if vals else 0.0

    def consistency_ok(self) -> bool:
        if self.consistency <= 0:
            return True
        tp = self.total_profit
        return tp > 0 and self.best_day < self.consistency * tp

    def required_total_profit(self) -> float:
        need = self.target
        if self.consistency > 0 and self.best_day > 0:
            need = max(need, self.best_day / self.consistency + 1.0)
        return need

    # ---- lifecycle -----------------------------------------------------
    def start_day(self, day: date, equity: Optional[float] = None) -> None:
        key = day.isoformat()
        if self.s.current_day == key:
            return
        if self.s.current_day is not None:
            self.end_day()
        self.s.current_day = key
        self.s.day_start_balance = self.s.balance
        self.s.day_start_equity = self.s.balance if equity is None else equity
        self.s.day_locked = False

    def end_day(self) -> None:
        self._check_pass()

    def record_trade(self, net_pnl: float) -> None:
        self.s.balance += net_pnl
        key = self.s.current_day or "unknown"
        self.s.daily_pnl[key] = float(self.s.daily_pnl.get(key, 0.0)) + net_pnl
        self.s.peak_balance = max(self.s.peak_balance, self.s.balance)
        if self.trailing:
            self._trail(self.s.balance)
        self._check_breach(self.s.balance)
        self._check_pass()

    def adjust_balance(self, new_balance: float) -> None:
        """Adopt the exchange's balance (funding, fee rounding) without counting a trade."""
        diff = new_balance - self.s.balance
        self.s.balance = new_balance
        if self.s.current_day:
            self.s.daily_pnl[self.s.current_day] = float(self.s.daily_pnl.get(self.s.current_day, 0.0)) + diff
        self.s.peak_balance = max(self.s.peak_balance, new_balance)
        self._check_breach(new_balance)

    def mark(self, unrealized_worst: float, unrealized_best: float = 0.0) -> None:
        """Intraday mark-to-market. Unrealized losses count toward every limit."""
        if self.trailing and unrealized_best > 0:
            self._trail(self.s.balance + unrealized_best)
        self._check_breach(self.s.balance + unrealized_worst)

    def _trail(self, equity: float) -> None:
        self.s.peak_equity = max(self.s.peak_equity, equity)
        if self.s.floor is None or self.max_dd <= 0:
            return
        new_floor = self.s.peak_equity - self.max_dd
        if self.lock_at_start:
            new_floor = min(new_floor, self.s.start_balance)
        self.s.floor = max(self.s.floor, new_floor)

    def _check_breach(self, equity: float) -> None:
        if not self.enabled or self.s.status != ACTIVE:
            return
        if equity <= self.equity_floor:
            self.s.status = FAILED
            self.s.status_reason = f"max drawdown breached: equity {equity:.2f} <= floor {self.equity_floor:.2f}"
        elif equity <= self.daily_floor():
            if self.dll_breach == "lock":
                self.s.day_locked = True
            else:
                self.s.status = FAILED
                self.s.status_reason = (f"daily loss limit breached: equity {equity:.2f} <= "
                                        f"daily floor {self.daily_floor():.2f}")

    def _check_pass(self) -> None:
        if not self.enabled or self.s.status != ACTIVE or self.target <= 0:
            return
        if (self.total_profit >= self.target and self.consistency_ok()
                and self.trading_days >= self.min_days):
            self.s.status = PASSED
            self.s.status_reason = (f"profit target reached: +{self.total_profit:.2f} over "
                                    f"{self.trading_days} days, best day {self.best_day:.2f}")


class RiskManager:
    def __init__(self, risk_cfg: dict, tracker: PropTracker, cost_bps_per_side: float = 2.0):
        c = dict(risk_cfg or {})
        self.t = tracker
        self.slip_frac = float(cost_bps_per_side) / 1e4  # half-spread + slippage estimate per fill
        self.risk_per_trade = float(c.get("risk_per_trade", 25.0))
        rp = c.get("risk_pct")
        self.risk_pct: Optional[float] = float(rp) if rp else None
        self.max_daily_loss = float(c.get("max_daily_loss", 200.0))
        cap = c.get("daily_profit_cap")
        self.daily_profit_cap = float(cap) if cap else 0.0
        self.max_trades = int(c.get("max_trades_per_day", 12))
        self.max_consec = int(c.get("max_consecutive_losses", 4))
        self.cooldown = timedelta(minutes=float(c.get("cooldown_after_loss_minutes", 0) or 0))
        self.max_open = int(c.get("max_open_positions", 1))
        self.max_leverage = float(c.get("max_leverage", 5.0))
        self.floor_buffer = float(c.get("floor_buffer", 100.0))
        self.dll_buffer = float(c.get("dll_buffer", 25.0))
        self.emergency_buffer = float(c.get("emergency_buffer", 25.0))
        self.stop_after_pass = bool(c.get("stop_after_pass", True))
        self.scale_near_target = bool(c.get("scale_down_near_target", True))
        self.dd_scale = float(c.get("drawdown_risk_scale", 1.0))
        self.dd_threshold = float(c.get("drawdown_scale_threshold", 1e18))
        self.min_reward_cost = float(c.get("min_reward_cost_ratio", 0.0) or 0.0)
        self.max_spread_bps = float(c.get("max_spread_bps", 0.0) or 0.0)
        self.trades_today = 0
        self.consec_losses = 0
        self.cooldown_until: Optional[datetime] = None
        self.locked_reason = ""

    # ---- day lifecycle -------------------------------------------------
    def start_day(self, day: date, equity: Optional[float] = None) -> None:
        self.t.start_day(day, equity)
        self.trades_today = 0
        self.consec_losses = 0
        self.locked_reason = ""
        self.cooldown_until = None

    def on_entry(self) -> None:
        self.trades_today += 1

    def export_counters(self) -> dict:
        return {
            "day": self.t.s.current_day,
            "trades_today": self.trades_today,
            "consec_losses": self.consec_losses,
            "locked_reason": self.locked_reason,
            "cooldown_until": self.cooldown_until.isoformat() if self.cooldown_until else None,
        }

    def restore_counters(self, c: dict) -> None:
        """Restore today's counters after a restart (ignored if they are from another day)."""
        if not c or c.get("day") != self.t.s.current_day:
            return
        self.trades_today = int(c.get("trades_today", 0))
        self.consec_losses = int(c.get("consec_losses", 0))
        self.locked_reason = str(c.get("locked_reason", ""))
        cu = c.get("cooldown_until")
        self.cooldown_until = datetime.fromisoformat(cu) if cu else None

    def on_trade_closed(self, trade: TradeRecord) -> None:
        self.t.record_trade(trade.net_pnl)
        if trade.net_pnl < 0:
            self.consec_losses += 1
            if self.cooldown:
                self.cooldown_until = trade.exit_time + self.cooldown
        else:
            self.consec_losses = 0
        dp = self.t.day_pnl()
        if dp <= -self.max_daily_loss:
            self.locked_reason = f"bot daily loss limit reached ({dp:.2f})"
        elif self.daily_profit_cap and dp >= self.daily_profit_cap:
            self.locked_reason = f"daily profit cap reached (+{dp:.2f})"
        elif self.max_consec and self.consec_losses >= self.max_consec:
            self.locked_reason = f"{self.consec_losses} consecutive losses"

    # ---- costs ---------------------------------------------------------
    def cost_per_unit(self, price: float, market: Market) -> float:
        """Estimated round-trip fees + spread + slippage per unit of size."""
        return price * 2.0 * (market.taker_fee + self.slip_frac)

    def reward_covers_costs(self, signal: Signal, market: Market) -> tuple[bool, str]:
        if self.min_reward_cost <= 0:
            return True, ""
        cost = self.cost_per_unit(signal.entry_ref, market)
        if signal.reward_per_unit < self.min_reward_cost * cost:
            return False, (f"target {signal.reward_per_unit:.4g} < {self.min_reward_cost:g}x "
                           f"round-trip cost {cost:.4g}")
        return True, ""

    # ---- gates ---------------------------------------------------------
    def can_open(self, now: datetime, open_positions: int = 0) -> tuple[bool, str]:
        t = self.t
        if t.status == FAILED:
            return False, "account failed: " + t.s.status_reason
        if t.status == PASSED and self.stop_after_pass:
            return False, "evaluation passed - trading stopped"
        if t.s.day_locked:
            return False, "prop daily loss limit hit (locked for the day)"
        if self.locked_reason:
            return False, self.locked_reason
        if self.trades_today >= self.max_trades:
            return False, f"max trades per day ({self.max_trades})"
        if self.max_consec and self.consec_losses >= self.max_consec:
            return False, "consecutive loss limit"
        if self.cooldown_until is not None and now < self.cooldown_until:
            return False, f"cooling down after a loss until {self.cooldown_until:%H:%M}"
        if open_positions >= self.max_open:
            return False, f"max open positions ({self.max_open})"
        dp = t.day_pnl()
        if dp <= -self.max_daily_loss:
            return False, "bot daily loss limit"
        if self.daily_profit_cap and dp >= self.daily_profit_cap:
            return False, "daily profit cap"
        if t.balance - t.equity_floor - self.floor_buffer <= 0:
            return False, "too close to the drawdown floor"
        if t.balance - t.daily_floor() - self.dll_buffer <= 0:
            return False, "too close to the prop daily loss limit"
        return True, ""

    def risk_budget(self, target_r: float = 1.5, open_risk: float = 0.0) -> float:
        t = self.t
        base = self.risk_pct * t.balance if self.risk_pct else self.risk_per_trade
        budget = base
        if t.balance < t.s.peak_balance - self.dd_threshold:
            budget *= self.dd_scale
        if self.scale_near_target and t.enabled and t.target > 0:
            remaining = t.required_total_profit() - t.total_profit
            if remaining > 0 and target_r > 0:
                budget = min(budget, max(remaining / target_r * 1.25, base * 0.25))
        # A full stop-out (plus other open trades' risk) must stay clear of every floor.
        budget = min(budget, t.balance - t.equity_floor - self.floor_buffer - open_risk)
        budget = min(budget, t.balance - t.daily_floor() - self.dll_buffer - open_risk)
        budget = min(budget, self.max_daily_loss + t.day_pnl() - open_risk)
        return max(budget, 0.0)

    def size_for(self, signal: Signal, market: Market, equity: Optional[float] = None,
                 open_notional: float = 0.0, open_risk: float = 0.0) -> tuple[float, float, str]:
        """Returns (size in base units, $ at risk incl. costs, reason-if-zero)."""
        entry = signal.entry_ref
        per = signal.risk_per_unit + self.cost_per_unit(entry, market)
        if per <= 0 or entry <= 0:
            return 0.0, 0.0, "invalid stop distance"
        budget = self.risk_budget(signal.reward_r or 1.5, open_risk)
        size = budget / per
        eq = self.t.balance if equity is None else equity
        lev = min(self.max_leverage, market.max_leverage * 0.9)
        notional_room = eq * lev - open_notional
        size = min(size, max(notional_room, 0.0) / entry)
        size = market.floor_size(size)
        if size < market.lot:
            if notional_room <= 0:
                return 0.0, 0.0, "leverage cap reached"
            return 0.0, 0.0, f"risk ${per * market.lot:.2f} per minimum lot exceeds budget ${budget:.2f}"
        return size, size * per, ""

    def must_flatten(self, unrealized: float) -> Optional[str]:
        """Emergency exits, checked on every update while positions are open."""
        t = self.t
        equity = t.balance + unrealized
        if equity <= t.equity_floor + self.emergency_buffer:
            return f"equity within ${self.emergency_buffer:.0f} of the drawdown floor"
        if equity <= t.daily_floor() + self.emergency_buffer:
            return f"equity within ${self.emergency_buffer:.0f} of the prop daily loss limit"
        if t.day_pnl() + unrealized <= -1.5 * self.max_daily_loss:
            return "hard daily loss kill-switch"
        return None
