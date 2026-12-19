"""Configuration: built-in defaults deep-merged with a YAML file.

Keys and secrets come from environment variables or a .env file, never YAML.
"""

from __future__ import annotations

import copy
import os
from pathlib import Path
from typing import Any

import yaml

DEFAULTS: dict[str, Any] = {
    "markets": {
        # Vest symbols, e.g. BTC-PERP, ETH-PERP, SOL-PERP, or stock/FX perps such as
        # AAPL-USD-PERP. Run `python -m vest_scalper markets` for the live list.
        "symbols": ["BTC-PERP", "ETH-PERP"],
        # Fallback specs for backtests. Paper and live trading read the real values
        # (decimals, taker fee, margin) from GET /exchangeInfo instead.
        "specs": {
            "BTC-PERP": {"price_decimals": 1, "size_decimals": 4},
            "ETH-PERP": {"price_decimals": 2, "size_decimals": 3},
            "SOL-PERP": {"price_decimals": 3, "size_decimals": 2},
        },
        "default_spec": {
            "price_decimals": 2,
            "size_decimals": 3,
            "taker_fee": 0.0005,  # 5 bps a side. CHECK `markets` output for the real fee.
            "init_margin_ratio": 0.05,
        },
    },
    # Prop evaluation rules (Vest Capital / any prop account). VERIFY every number
    # against your own account's rules page; the bot refuses live trading on a
    # prop account until you set rules_verified: true.
    "prop": {
        "enabled": True,
        "rules_verified": False,
        "starting_balance": 10000.0,
        "profit_target": 1000.0,
        "max_drawdown": 1000.0,  # floor = starting_balance - max_drawdown
        "drawdown_type": "static",  # "static" (floor never moves) or "trailing" (follows the equity high)
        "trailing_locks_at_start": True,  # a trailing floor stops at the starting balance
        "daily_loss_limit": 500.0,  # null = none
        "daily_loss_basis": "higher",  # "balance", "equity" or "higher" of the two at the reset
        "daily_loss_breach": "fail",  # "fail" (account closed) or "lock" (no more trading that day)
        "day_reset_timezone": "UTC",
        "day_reset_time": "00:00",
        "consistency_pct": None,  # e.g. 0.4 = best day must be < 40% of total profit
        "min_trading_days": 0,
        # If the bot starts on an account that has already traded, set these from
        # your dashboard so the bot knows where the floor really is.
        "resume_floor": None,
        "resume_best_day": None,
    },
    # The bot's own, stricter risk rules.
    "risk": {
        "risk_per_trade": 25.0,  # $ lost at the stop, including estimated fees and slippage
        "risk_pct": None,  # or a fraction of balance, e.g. 0.0025 = 0.25%
        "max_daily_loss": 200.0,  # bot stops for the day here (keep it well inside the prop limit)
        "daily_profit_cap": 400.0,  # stop for the day after a big win (consistency rules). null = off
        "max_trades_per_day": 12,
        "max_consecutive_losses": 4,  # per day
        "cooldown_after_loss_minutes": 5,
        "max_open_positions": 1,
        "max_leverage": 5.0,  # cap on total notional / equity
        "floor_buffer": 100.0,  # a stop-out must never land within this of the drawdown floor
        "dll_buffer": 25.0,  # ...or within this of the prop daily loss limit
        "emergency_buffer": 25.0,  # flatten everything if equity gets this close to either limit
        "stop_after_pass": True,
        "scale_down_near_target": True,
        "drawdown_risk_scale": 0.5,  # trade at this fraction of size while in drawdown...
        "drawdown_scale_threshold": 300.0,  # ...more than this below the best balance
        "min_reward_cost_ratio": 3.0,  # target must be >= 3x the round-trip fees + slippage
        "max_spread_bps": 6.0,  # live/paper: skip entries when the book is wider than this
    },
    "session": {
        "timezone": "UTC",
        "entry_windows": ["00:00-24:00"],
        "weekdays": [0, 1, 2, 3, 4, 5, 6],
        "blackouts": [],
    },
    "strategies": {
        "enabled": ["ema_pullback", "bb_reversion"],  # priority order
        "ema_pullback": {
            "timeframe": 3,
            "fast_ema": 8,
            "slow_ema": 21,
            "slope_lookback": 3,
            "atr_period": 14,
            "rsi_period": 7,
            "rsi_long_max": 70.0,
            "rsi_short_min": 30.0,
            "touch_atr": 0.3,
            "swing_lookback": 3,
            "stop_buffer_atr": 0.2,
            "min_stop_atr": 0.6,
            "max_stop_atr": 2.5,
            "min_stop_bps": 15.0,
            "max_stop_bps": 120.0,
            "target_r": 1.5,
            "vwap_filter": True,
            "max_vwap_distance_atr": 3.0,
            "cooldown_bars": 3,
            "max_entries": 6,
        },
        "bb_reversion": {
            "timeframe": 3,
            "bb_period": 20,
            "bb_std": 2.2,
            "rsi_period": 7,
            "rsi_oversold": 25.0,
            "rsi_overbought": 75.0,
            "atr_period": 14,
            "trend_ema": 50,
            "slope_lookback": 5,
            "max_trend_slope_atr": 0.15,  # per bar; steeper = trending, don't fade it
            "stop_buffer_atr": 0.3,
            "min_stop_bps": 15.0,
            "max_stop_bps": 120.0,
            "min_target_r": 1.0,
            "max_target_r": 2.5,
            "cooldown_bars": 4,
            "max_entries": 6,
        },
        "squeeze_breakout": {
            "timeframe": 5,
            "bb_period": 20,
            "bb_std": 2.0,
            "squeeze_lookback": 120,
            "squeeze_percentile": 0.15,
            "min_squeeze_bars": 3,
            "breakout_lookback": 12,
            "volume_mult": 1.5,
            "atr_period": 14,
            "stop_atr": 1.2,
            "min_stop_bps": 20.0,
            "max_stop_bps": 150.0,
            "target_r": 2.0,
            "trend_ema": 50,
            "trend_filter": True,
            "cooldown_bars": 6,
            "max_entries": 3,
        },
    },
    "management": {
        "breakeven_at_r": 1.0,  # move the stop to break-even once the trade is +1R
        "breakeven_cover_fees": True,  # ...placed far enough past entry to cover round-trip fees
        "breakeven_offset_bps": 1.0,
        "time_stop_minutes": 45,  # scalps that haven't resolved get closed
        "flatten_at_day_reset": False,
    },
    "backtest": {
        "slippage_bps": 1.0,  # per fill, on top of the half-spread
        "half_spread_bps": 1.0,  # klines are built from the book mid; fills pay half the spread
        "taker_fee": None,  # null = use the market spec's fee
        "prop_max_days": 30,
    },
    "live": {
        "rest_url": "https://server-prod.hz.vestmarkets.com/v2",
        "ws_url": "wss://ws-prod.hz.vestmarkets.com/ws?version=1.0&xwebsocketserver=restserver0",
        "router_address": "0x919386306C47b2Fe1036e3B4F7C40D22D2461a23",
        "use_websocket": True,
        "poll_seconds": 2,
        "account_refresh_seconds": 5,
        "max_slippage_bps": 25.0,  # worst price allowed on market orders
        "fill_timeout_seconds": 6,
        "recv_window_ms": 10000,
        "set_leverage": True,
        "leverage": 5,
        "warmup_minutes": 500,
        "state_file": "state/vest_prop_state.json",
        "journal_file": "logs/vest_trades.csv",
        "log_file": "logs/vest_bot.log",
    },
}


def deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def load_config(path: str | os.PathLike | None) -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    if path:
        p = Path(path)
        if not p.exists():
            raise FileNotFoundError(f"config file not found: {p}")
        with p.open("r", encoding="utf-8") as fh:
            user = yaml.safe_load(fh) or {}
        cfg = deep_merge(cfg, user)
    return cfg


def load_dotenv(path: str = ".env") -> None:
    """Minimal .env loader (KEY=VALUE lines). Existing env vars win."""
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


def credentials() -> tuple[str, str, int]:
    """(api_key, signing_private_key, account_group) for trading."""
    key = os.environ.get("VEST_API_KEY", "").strip()
    signer = os.environ.get("VEST_SIGNING_PRIVATE_KEY", "").strip()
    group = os.environ.get("VEST_ACCOUNT_GROUP", "").strip()
    if not key or not signer or group == "":
        raise RuntimeError(
            "Missing Vest credentials. Set VEST_API_KEY, VEST_SIGNING_PRIVATE_KEY and VEST_ACCOUNT_GROUP "
            "in .env (run `python -m vest_scalper register` to create them; see .env.example)."
        )
    return key, signer, int(group)


def config_warnings(cfg: dict) -> list[str]:
    """Settings that would stop the bot from trading, or let one bad day breach the account."""
    out = []
    prop, risk = cfg.get("prop", {}), cfg.get("risk", {})
    budget = float(risk.get("risk_per_trade") or 0)
    if risk.get("risk_pct"):
        budget = float(risk["risk_pct"]) * float(prop.get("starting_balance", 0) or 0)
    if prop.get("enabled", True):
        dd = float(prop.get("max_drawdown") or 0)
        if dd and float(risk.get("floor_buffer", 0)) >= dd:
            out.append(f"risk.floor_buffer ({risk.get('floor_buffer')}) >= prop.max_drawdown ({dd:g}): "
                       "the bot will never open a trade. Lower floor_buffer.")
        dll = prop.get("daily_loss_limit")
        if dll and float(risk.get("max_daily_loss", 0)) >= float(dll):
            out.append(f"risk.max_daily_loss ({risk.get('max_daily_loss')}) >= prop.daily_loss_limit ({dll}): "
                       "keep the bot's daily stop well inside the prop limit.")
        if dll and budget >= float(dll) / 3:
            out.append(f"risk per trade (~{budget:g}) is over a third of the prop daily loss limit ({dll}).")
    if budget > float(risk.get("max_daily_loss", 1e18)):
        out.append(f"risk per trade (~{budget:g}) is larger than risk.max_daily_loss.")
    return out
