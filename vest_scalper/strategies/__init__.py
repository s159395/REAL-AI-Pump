from .base import Strategy, StrategyContext
from .bb_reversion import BollingerReversion
from .ema_pullback import EmaPullback
from .squeeze_breakout import SqueezeBreakout

REGISTRY = {
    EmaPullback.name: EmaPullback,
    BollingerReversion.name: BollingerReversion,
    SqueezeBreakout.name: SqueezeBreakout,
}


def build_strategies(cfg: dict, market, clock) -> list[Strategy]:
    """Instantiate the enabled strategies (in priority order) for one market."""
    scfg = cfg.get("strategies", {})
    out = []
    for name in scfg.get("enabled", []):
        if name not in REGISTRY:
            raise ValueError(f"unknown strategy '{name}'. Available: {', '.join(REGISTRY)}")
        out.append(REGISTRY[name](scfg.get(name, {}), market, clock))
    return out


__all__ = ["Strategy", "StrategyContext", "REGISTRY", "build_strategies",
           "EmaPullback", "BollingerReversion", "SqueezeBreakout"]
