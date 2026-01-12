from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional, Tuple
import random

from bot_core.strategies.strategy_registry_v2 import StrategyEntry


@dataclass
class PickInfo:
    reason: str


class StrategySelectorV2:
    """
    Selects a strategy using experience_summary.json (by_strategy) + dominance guard.

    dominance_hardblock:
      - uses PROJECTED dominance in a fixed rolling window = recent_window
      - projected = (count_in_recent + 1) / recent_window
      - hardblock triggers when projected >= dominance_threshold

    soft penalty:
      - uses current dominance share from summary["dominance"] (already computed by ExperienceStoreV1)
    """

    def __init__(
        self,
        min_trades: int = 20,
        winrate_floor: float = 0.45,
        explore_rate: float = 0.10,
        seed: int = 42,
        dominance_threshold: float = 0.70,
        dominance_penalty: float = 15.0,
        dominance_hardblock: bool = False,
    ):
        self.min_trades = int(min_trades)
        self.winrate_floor = float(winrate_floor)
        self.explore_rate = float(explore_rate)
        self.rng = random.Random(int(seed))

        self.dominance_threshold = float(dominance_threshold)
        self.dominance_penalty = float(dominance_penalty)
        self.dominance_hardblock = bool(dominance_hardblock)

    def _recent_window(self, summary: dict) -> int:
        try:
            w = int((summary or {}).get("recent_window", 100) or 100)
        except Exception:
            w = 100
        return max(1, w)

    def _recent_list(self, summary: dict) -> list:
        recent = (summary or {}).get("recent_strategies") or []
        return recent if isinstance(recent, list) else []

    def _recent_count(self, strategy_key: str, summary: dict) -> int:
        recent = self._recent_list(summary)
        return sum(1 for x in recent if x == strategy_key)

    def _projected_share(
        self, strategy_key: str, summary: dict
    ) -> Tuple[float, int, int]:
        """
        Projected dominance share if we pick `strategy_key` NOW.
        IMPORTANT: denominator is ALWAYS the configured recent_window (fixed rolling window).
        Returns: (projected_share, projected_count, window)
        """
        w = self._recent_window(summary)
        c = self._recent_count(strategy_key, summary)

        proj_count = c + 1
        projected = proj_count / w

        if projected < 0.0:
            projected = 0.0
        if projected > 1.0:
            projected = 1.0

        return projected, proj_count, w

    def _recent_share(self, strategy_key: str, summary: dict) -> float:
        dom = (summary or {}).get("dominance") or {}
        try:
            v = float(dom.get(strategy_key, 0.0) or 0.0)
        except Exception:
            v = 0.0
        return max(0.0, min(1.0, v))

    def _base_score(self, key: str, summary: dict) -> Tuple[float, str]:
        by = (summary or {}).get("by_strategy") or {}
        st = by.get(key) or {}

        trades = int(st.get("trades", 0) or 0)
        winrate = float(st.get("winrate", 0.0) or 0.0)
        pnl_avg = float(st.get("pnl_avg", 0.0) or 0.0)

        if trades < self.min_trades:
            return 10.0, f"base=10 (low_trades={trades}<{self.min_trades})"

        score = 100.0 * winrate + 2.0 * pnl_avg
        if winrate < self.winrate_floor:
            score -= 25.0

        return (
            score,
            f"base={score:.2f} (trades={trades} wr={winrate:.3f} pnl_avg={pnl_avg:.3f})",
        )

    def pick(
        self,
        registry: List[StrategyEntry],
        summary: Optional[dict] = None,
    ) -> Tuple[StrategyEntry, PickInfo]:
        summary = summary or {}

        enabled = [e for e in registry if getattr(e, "enabled", False)]
        if not enabled:
            return registry[0], PickInfo("no enabled strategies; fallback to first")

        # --- Explore (BUT respect strict hardblock if enabled) ---
        if self.rng.random() < self.explore_rate:
            e = self.rng.choice(enabled)
            sh = self._recent_share(e.key, summary)

            if self.dominance_hardblock:
                projected, proj_count, w = self._projected_share(e.key, summary)
                if projected >= self.dominance_threshold:
                    pool = []
                    for ee in enabled:
                        p2, _, _ = self._projected_share(ee.key, summary)
                        if p2 < self.dominance_threshold:
                            pool.append(ee)

                    if pool:
                        e = self.rng.choice(pool)
                        sh = self._recent_share(e.key, summary)
                        p2, c2, w2 = self._projected_share(e.key, summary)
                        return e, PickInfo(
                            f"explore redirected -> pick={e.key} dom_share={sh:.2f} projected={p2:.2f} (count={c2}/{w2})"
                        )

                    return e, PickInfo(
                        f"explore forced (all violate) -> pick={e.key} dom_share={sh:.2f} projected={projected:.2f} (count={proj_count}/{w})"
                    )

            return e, PickInfo(
                f"explore_rate={self.explore_rate:.3f} pick={e.key} dom_share={sh:.2f}"
            )

        scored: list[tuple[float, StrategyEntry, str]] = []
        hardblocked: list[tuple[StrategyEntry, str]] = []

        for e in enabled:
            base, base_r = self._base_score(e.key, summary)
            share = self._recent_share(e.key, summary)

            # --- STRICT hardblock: projected >= threshold ---
            if self.dominance_hardblock:
                projected, proj_count, w = self._projected_share(e.key, summary)
                if projected >= self.dominance_threshold:
                    hardblocked.append(
                        (
                            e,
                            f"hardblock projected={projected:.2f} >= {self.dominance_threshold:.2f} (count={proj_count}/{w})",
                        )
                    )
                    continue

            # --- Soft penalty mode ---
            if share >= self.dominance_threshold:
                scale = (share - self.dominance_threshold) / max(
                    1e-9, (1.0 - self.dominance_threshold)
                )
                dom_pen = self.dominance_penalty * max(0.0, min(1.0, scale))
                base -= dom_pen
                reason = (
                    base_r
                    + f" dom_pen=-{dom_pen:.2f} (share={share:.2f} thr={self.dominance_threshold:.2f})"
                )
            else:
                reason = base_r + f" dom_ok (share={share:.2f})"

            score = base + self.rng.random() * 1e-6
            scored.append((score, e, reason))

        # If everything got hardblocked, fallback to best base score (won't deadlock)
        if not scored and hardblocked:
            for e, r in hardblocked:
                base, base_r = self._base_score(e.key, summary)
                scored.append((base + self.rng.random() * 1e-6, e, base_r + " | " + r))

        scored.sort(key=lambda x: x[0], reverse=True)
        best_score, best_entry, best_reason = scored[0]
        return best_entry, PickInfo(
            f"pick={best_entry.key} score={best_score:.4f} | {best_reason}"
        )
