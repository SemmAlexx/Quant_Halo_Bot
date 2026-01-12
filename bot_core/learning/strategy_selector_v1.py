from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Tuple

from bot_core.strategies.strategy_registry_v1 import StrategyEntry


@dataclass
class SelectionResult:
    chosen_name: str
    reason: str


class StrategySelectorV1:
    """
    Picks a strategy using experience_summary.json (by_strategy stats).
    Ferrari rules:
      - prefer strategies with enough trades
      - penalize low winrate
      - prefer higher avg pnl
      - if not enough data, fallback to newest (v3) or first available
    """

    def __init__(
        self,
        min_trades: int = 20,
        winrate_floor: float = 0.45,
        explore_rate: float = 0.10,
        seed: int = 42,
    ):
        self.min_trades = min_trades
        self.winrate_floor = winrate_floor
        self.explore_rate = explore_rate
        self._seed = seed

    def pick(
        self, registry: List[StrategyEntry], summary: Dict
    ) -> Tuple[StrategyEntry, SelectionResult]:
        import random

        random.seed(self._seed)

        enabled = [e for e in registry if e.enabled]
        if not enabled:
            raise RuntimeError("No strategies enabled in registry")

        by_strategy = (summary or {}).get("by_strategy", {}) or {}

        # Exploration (occasionally try non-top to avoid local optimum)
        if random.random() < self.explore_rate:
            choice = random.choice(enabled)
            return choice, SelectionResult(
                choice.name, f"explore_rate={self.explore_rate:.2f} random pick"
            )

        scored = []
        for e in enabled:
            st = by_strategy.get(e.name, {}) or {}
            trades = int(st.get("trades", 0) or 0)
            winrate = float(st.get("winrate", 0.0) or 0.0)
            pnl_avg = float(st.get("pnl_avg", 0.0) or 0.0)

            # Cold-start: allow but low priority
            cold = trades < self.min_trades

            # Simple score: winrate weight + pnl weight
            # (keep it stable and interpretable)
            score = (winrate * 100.0) + (pnl_avg * 2.0)

            # penalties
            if trades >= self.min_trades and winrate < self.winrate_floor:
                score -= 25.0
            if cold:
                score -= 10.0

            scored.append((score, e, trades, winrate, pnl_avg))

        scored.sort(key=lambda x: x[0], reverse=True)
        best = scored[0]

        score, entry, trades, winrate, pnl_avg = best
        reason = f"best_score={score:.2f} trades={trades} winrate={winrate:.2%} pnl_avg={pnl_avg:.4f}"

        # Fallback: if everyone is cold, prefer v3 if present
        if all(
            int(((by_strategy.get(s.name, {}) or {}).get("trades", 0) or 0))
            < self.min_trades
            for s in enabled
        ):
            v3 = next((s for s in enabled if "v3" in s.name), None)
            if v3 is not None:
                return v3, SelectionResult(v3.name, "cold-start fallback → prefer v3")

        return entry, SelectionResult(entry.name, reason)
