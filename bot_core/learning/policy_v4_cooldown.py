from dataclasses import dataclass
from typing import Any, Dict, Optional


@dataclass
class PolicyDecision:
    allow: bool
    reason: str = ""
    leverage: Optional[int] = None
    risk_per_trade: Optional[float] = None
    cooldown_until: Optional[int] = None  # NEW


class PolicyV4Cooldown:
    def __init__(
        self,
        sl_streak_limit: int = 3,
        cooldown_episodes: int = 15,
        tiny_risk: float = 0.006,
        tiny_leverage: int = 1,
        use_tiny_mode: bool = True,
        streak_scope: str = "strategy",  # "global" | "strategy" | "symbol"
    ):
        self.sl_streak_limit = sl_streak_limit
        self.cooldown_episodes = cooldown_episodes
        self.tiny_risk = tiny_risk
        self.tiny_leverage = tiny_leverage
        self.use_tiny_mode = use_tiny_mode
        self.streak_scope = streak_scope

    def _key(self, signal) -> str:
        if self.streak_scope == "symbol":
            return f"symbol:{signal.symbol}"
        if self.streak_scope == "strategy":
            return f"strategy:{signal.strategy}"
        return "global"

    def decide(self, signal, summary: Dict[str, Any], ep: int) -> PolicyDecision:
        summary = summary or {}
        streaks = summary.get("sl_streaks", {}) or {}
        cooldowns = summary.get("cooldowns", {}) or {}

        k = self._key(signal)

        # cooldown is ACTIVE for ep in [.., cd_until] inclusive
        cd_until = int(cooldowns.get(k, 0) or 0)
        if ep <= cd_until:
            left = cd_until - ep + 1  # inclusive countdown -> never 0
            return PolicyDecision(
                allow=False,
                reason=f"BLOCK: cooldown active ({left} left) until ep={cd_until}",
            )

        sl_streak = int(streaks.get(k, 0) or 0)
        if sl_streak >= self.sl_streak_limit:
            # Make cooldown last exactly cooldown_episodes episodes (inclusive end)
            new_cd_until = ep + int(self.cooldown_episodes) - 1

            if self.use_tiny_mode:
                return PolicyDecision(
                    allow=True,
                    reason=(
                        f"ALLOW (tiny): sl_streak={sl_streak} >= {self.sl_streak_limit} "
                        f"→ start cooldown until ep={new_cd_until}"
                    ),
                    leverage=self.tiny_leverage,
                    risk_per_trade=self.tiny_risk,
                    cooldown_until=new_cd_until,
                )

            return PolicyDecision(
                allow=False,
                reason=(
                    f"BLOCK: sl_streak={sl_streak} >= {self.sl_streak_limit} "
                    f"→ start cooldown until ep={new_cd_until}"
                ),
                cooldown_until=new_cd_until,
            )

        return PolicyDecision(allow=True, reason="ALLOW")
