from __future__ import annotations

from dataclasses import dataclass
from typing import Any, List, Optional


@dataclass
class StrategyEntry:
    key: str  # MUST match signal.strategy stored in trades/experience summary
    instance: Any
    enabled: bool = True


def _strategy_key_from_instance(inst: Any) -> Optional[str]:
    # Try common attribute names first
    for attr in ("STRATEGY", "strategy", "strategy_name", "NAME", "name"):
        if hasattr(inst, attr):
            v = getattr(inst, attr)
            if isinstance(v, str) and v.strip():
                return v.strip()
    return None


def build_registry_v2() -> List[StrategyEntry]:
    """
    Build strategy registry with keys that match what gets stored in trades.jsonl
    (signal.strategy).

    IMPORTANT:
    - We dedupe by key to avoid accidental duplicate strategy registration.
    """
    out: List[StrategyEntry] = []
    seen_keys: set[str] = set()

    def add(inst: Any, fallback_key: str, enabled: bool = True) -> None:
        key = _strategy_key_from_instance(inst) or fallback_key
        if key in seen_keys:
            return
        out.append(StrategyEntry(key=key, instance=inst, enabled=enabled))
        seen_keys.add(key)

    # v1
    try:
        from bot_core.strategies.simple_trend_v1 import SimpleTrendStrategyV1  # type: ignore

        add(SimpleTrendStrategyV1(), "simple_trend_v1", enabled=True)
    except Exception:
        pass

    # v2
    try:
        from bot_core.strategies.simple_trend_v2 import SimpleTrendStrategyV2  # type: ignore

        add(SimpleTrendStrategyV2(), "simple_trend_v2", enabled=True)
    except Exception:
        pass

    # v3
    try:
        from bot_core.strategies.simple_trend_v3 import SimpleTrendStrategyV3  # type: ignore

        add(SimpleTrendStrategyV3(), "simple_trend_v3_ema_rsi_atr", enabled=True)
    except Exception:
        pass

    # mean reversion
    try:
        from bot_core.strategies.mean_reversion_atr_v1 import MeanReversionATRStrategyV1  # type: ignore

        add(MeanReversionATRStrategyV1(), "mean_reversion_atr_v1", enabled=True)
    except Exception:
        pass

    # breakout
    try:
        from bot_core.strategies.breakout_volatility_v1 import BreakoutVolatilityStrategyV1  # type: ignore

        add(BreakoutVolatilityStrategyV1(), "breakout_volatility_v1", enabled=True)
    except Exception:
        pass

    # pullback
    try:
        from bot_core.strategies.trend_pullback_v1 import TrendPullbackStrategyV1  # type: ignore

        add(TrendPullbackStrategyV1(), "trend_pullback_v1", enabled=True)
    except Exception:
        pass

    return out


def keys(reg: List[StrategyEntry]) -> List[str]:
    return [e.key for e in reg if e.enabled]
