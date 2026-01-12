from __future__ import annotations

from dataclasses import dataclass
from typing import Dict


@dataclass
class PolicyDecision:
    allow: bool
    reason: str
    leverage: int
    risk_per_trade: float  # fraction, e.g. 0.01 = 1%


class PolicyV2RiskTuner:
    """
    Risk & leverage tuner based on experience_summary.json + recent performance.

    Reads:
      - summary["by_strategy"][strategy_key]: trades, winrate, pnl_avg
      - summary["recent"]["sl_streak"]: consecutive SL count

    IMPORTANT:
      - When enable_internal_cooldown=False, this policy will NEVER block.
        It will switch to "safe mode" (min risk & min leverage) on bad streaks.
    """

    def __init__(
        self,
        lev_min: int = 1,
        lev_max: int = 5,
        risk_min: float = 0.005,  # 0.5%
        risk_base: float = 0.010,  # 1.0%
        risk_max: float = 0.015,  # 1.5%
        min_trades_conf: int = 30,
        sl_streak_block: int = 4,
        cooldown_after_block: int = 5,
        enable_internal_cooldown: bool = True,  # NEW
    ):
        self.lev_min = lev_min
        self.lev_max = lev_max
        self.risk_min = risk_min
        self.risk_base = risk_base
        self.risk_max = risk_max
        self.min_trades_conf = min_trades_conf

        self.sl_streak_block = sl_streak_block
        self.cooldown_after_block = cooldown_after_block
        self.enable_internal_cooldown = enable_internal_cooldown

        self._cooldown = 0  # internal episode counter (only if enabled)

    def _clamp(self, x: float, lo: float, hi: float) -> float:
        return max(lo, min(hi, x))

    def decide(self, signal, summary: Dict) -> PolicyDecision:
        summary = summary or {}

        # Base values
        lev = int(getattr(signal, "leverage", self.lev_min) or self.lev_min)
        lev = max(self.lev_min, min(self.lev_max, lev))
        risk = float(self.risk_base)

        # Recent streak info
        recent = summary.get("recent", {}) or {}
        sl_streak = int(recent.get("sl_streak", 0) or 0)

        # If internal cooldown is enabled, enforce it first
        if self.enable_internal_cooldown and self._cooldown > 0:
            self._cooldown -= 1
            return PolicyDecision(
                allow=False,
                reason=f"BLOCK: cooldown active ({self._cooldown} left)",
                leverage=self.lev_min,
                risk_per_trade=self.risk_min,
            )

        # If streak is too large:
        # - with internal cooldown: BLOCK and start cooldown
        # - without internal cooldown: SAFE MODE (allow trade but with tiny risk)
        if sl_streak >= self.sl_streak_block:
            if self.enable_internal_cooldown:
                self._cooldown = int(self.cooldown_after_block)
                return PolicyDecision(
                    allow=False,
                    reason=f"BLOCK: SL streak={sl_streak} -> cooldown {self.cooldown_after_block}",
                    leverage=self.lev_min,
                    risk_per_trade=self.risk_min,
                )

            # SAFE MODE (no blocking)
            return PolicyDecision(
                allow=True,
                reason=f"SAFE: SL streak={sl_streak} (no-block) -> min risk/lev",
                leverage=self.lev_min,
                risk_per_trade=self.risk_min,
            )

        # Strategy stats
        by_strategy = summary.get("by_strategy", {}) or {}
        st = by_strategy.get(getattr(signal, "strategy", ""), {}) or {}

        trades = int(st.get("trades", 0) or 0)
        winrate = float(st.get("winrate", 0.0) or 0.0)
        pnl_avg = float(st.get("pnl_avg", 0.0) or 0.0)

        # If we have enough data, adapt a bit
        if trades >= self.min_trades_conf:
            if winrate >= 0.62:
                risk += 0.003
                lev += 1
            elif winrate <= 0.48:
                risk -= 0.003
                lev -= 1

            if pnl_avg > 6:
                risk += 0.001
            elif pnl_avg < 1:
                risk -= 0.001

        # If recent SL streak > 0, step down slightly (still allow)
        if sl_streak > 0:
            risk -= 0.001 * sl_streak
            lev -= 1

        risk = self._clamp(risk, self.risk_min, self.risk_max)
        lev = max(self.lev_min, min(self.lev_max, int(lev)))

        return PolicyDecision(
            allow=True,
            reason=f"tuned(trades={trades}, wr={winrate:.2%}, pnl_avg={pnl_avg:.2f}, sl_streak={sl_streak})",
            leverage=lev,
            risk_per_trade=risk,
        )
