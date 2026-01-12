from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List


@dataclass
class StrategyEntry:
    name: str
    instance: Any
    enabled: bool = True


def build_registry_v1() -> List[StrategyEntry]:
    """
    Registry of available strategies.
    Safe imports: if a strategy file doesn't exist, we just skip it.
    """
    entries: List[StrategyEntry] = []

    # v1
    try:
        from bot_core.strategies.simple_trend_v1 import (
            SimpleTrendStrategyV1,  # type: ignore
        )

        entries.append(
            StrategyEntry(name="simple_trend_v1", instance=SimpleTrendStrategyV1())
        )
    except Exception:
        pass

    # v2
    try:
        from bot_core.strategies.simple_trend_v2 import (
            SimpleTrendStrategyV2,  # type: ignore
        )

        entries.append(
            StrategyEntry(name="simple_trend_v2", instance=SimpleTrendStrategyV2())
        )
    except Exception:
        pass

    # v3 (exists for sure)
    try:
        from bot_core.strategies.simple_trend_v3 import (
            SimpleTrendStrategyV3,  # type: ignore
        )

        entries.append(
            StrategyEntry(name="simple_trend_v3", instance=SimpleTrendStrategyV3())
        )
    except Exception:
        pass

    return entries


def registry_names(reg: List[StrategyEntry]) -> List[str]:
    return [e.name for e in reg if e.enabled]


def registry_map(reg: List[StrategyEntry]) -> Dict[str, StrategyEntry]:
    return {e.name: e for e in reg if e.enabled}
