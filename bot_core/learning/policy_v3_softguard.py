from __future__ import annotations

from dataclasses import dataclass


@dataclass
class PolicyDecision:
    allow: bool
    reason: str
    leverage: int
    risk_per_trade: float


class PolicyV3SoftGuard:
    """
    Мета: не вбивати торгову частоту.
    - SL-streak блокує, але коротше
    - якщо мало історії по стратегії — НЕ блокуємо, просто знижуємо ризик/плече
    """

    def __init__(
        self,
        max_sl_streak: int = 3,
        min_trades_for_strict: int = 60,
        hard_winrate_floor: float = 0.42,
        base_risk: float = 0.01,
        low_risk: float = 0.007,
    ):
        self.max_sl_streak = max_sl_streak
        self.min_trades_for_strict = min_trades_for_strict
        self.hard_winrate_floor = hard_winrate_floor
        self.base_risk = base_risk
        self.low_risk = low_risk

    def decide(self, signal, summary) -> PolicyDecision:
        recent = (summary or {}).get("recent", {}) or {}
        sl_streak = int(recent.get("sl_streak", 0))

        by_strategy = (summary or {}).get("by_strategy", {}) or {}
        st = by_strategy.get(signal.strategy, {}) or {}
        n = int(st.get("trades", 0))
        wr = float(st.get("winrate", 0.0)) if st.get("winrate") is not None else 0.0

        # 1) Hard safety: SL streak
        if sl_streak >= self.max_sl_streak:
            return PolicyDecision(
                allow=False,
                reason=f"BLOCK: sl_streak={sl_streak} >= {self.max_sl_streak}",
                leverage=1,
                risk_per_trade=self.low_risk,
            )

        # 2) If we have enough history, enforce winrate floor softly
        if n >= self.min_trades_for_strict and wr < self.hard_winrate_floor:
            # instead of block, trade tiny (Ferrari: survive)
            return PolicyDecision(
                allow=True,
                reason=f"ALLOW (tiny): n={n} wr={wr:.2f} < floor={self.hard_winrate_floor}",
                leverage=1,
                risk_per_trade=self.low_risk,
            )

        # 3) Default: allow with normal risk, leverage from signal
        lev = int(getattr(signal, "leverage", 2) or 2)
        lev = max(1, min(3, lev))
        return PolicyDecision(
            allow=True,
            reason=f"ALLOW: sl_streak={sl_streak} n={n} wr={wr:.2f}",
            leverage=lev,
            risk_per_trade=self.base_risk,
        )
