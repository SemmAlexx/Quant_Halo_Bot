from dataclasses import dataclass
from typing import Any, Dict


@dataclass
class PolicyDecision:
    allow: bool
    reason: str
    leverage: int


class PolicyV1:
    """
    Very pragmatic v1 policy:
    - uses rolling winrate/pnl from experience_summary.json
    - adjusts leverage down if winrate is low
    - can block trades on "toxic" (strategy,symbol) combos
    """

    def __init__(
        self,
        min_trades_to_trust: int = 8,
        toxic_winrate: float = 0.35,
        reduce_leverage_winrate: float = 0.45,
        max_leverage: int = 3,
        min_leverage: int = 1,
    ):
        self.min_trades_to_trust = min_trades_to_trust
        self.toxic_winrate = toxic_winrate
        self.reduce_leverage_winrate = reduce_leverage_winrate
        self.max_leverage = max_leverage
        self.min_leverage = min_leverage

    def decide(self, signal: Any, summary: Dict[str, Any]) -> PolicyDecision:
        strat = getattr(signal, "strategy", "")
        sym = getattr(signal, "symbol", "")

        key = f"{strat}::{sym}"
        by_ss = (summary or {}).get("by_strat_symbol", {})
        stats = by_ss.get(key)

        lev = int(getattr(signal, "leverage", 1))
        lev = max(self.min_leverage, min(self.max_leverage, lev))

        if not stats or stats.get("n", 0) < self.min_trades_to_trust:
            return PolicyDecision(True, "policy: not enough history → allow", lev)

        winrate = float(stats.get("winrate", 0.0))
        pnl_avg = float(stats.get("pnl_avg", 0.0))

        if winrate <= self.toxic_winrate and pnl_avg < 0:
            return PolicyDecision(
                False,
                f"policy: BLOCK toxic combo {key} (winrate={winrate:.2f}, pnl_avg={pnl_avg:.2f})",
                lev,
            )

        if winrate <= self.reduce_leverage_winrate:
            lev2 = max(self.min_leverage, lev - 1)
            return PolicyDecision(
                True,
                f"policy: reduce leverage (winrate={winrate:.2f}) {lev}->{lev2}",
                lev2,
            )

        # If strong winrate, we keep leverage (v1 is conservative)
        return PolicyDecision(
            True, f"policy: ok (winrate={winrate:.2f}, pnl_avg={pnl_avg:.2f})", lev
        )
