from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple
import random

import pandas as pd

from bot_core.strategies.strategy_registry_v2 import StrategyEntry


@dataclass
class PickResult:
    strategy_key: str
    reason: str


class StrategyPickerV2:
    """
    Picks a strategy from registry based on simple regime detection + experience summary.

    + HARD dominance block:
      if a strategy share in recent_window > dominance_threshold, we temporarily exclude it
      (after warmup) so the picker cannot get stuck in one strategy.
    """

    def __init__(
        self,
        seed: int = 42,
        explore_eps: float = 0.02,
        min_trades_conf: int = 150,
        dominance_threshold: float = 0.70,
        dominance_warmup: int = 60,  # start applying dominance rule after N recent closes exist
    ):
        self.rng = random.Random(seed)
        self.explore_eps = float(explore_eps)
        self.min_trades_conf = int(min_trades_conf)
        self.dominance_threshold = float(dominance_threshold)
        self.dominance_warmup = int(dominance_warmup)

    # --- indicators (local, lightweight) ---
    def _ema(self, s: pd.Series, span: int) -> pd.Series:
        return s.ewm(span=span, adjust=False).mean()

    def _atr(self, df: pd.DataFrame, period: int = 14) -> pd.Series:
        high = df["high"]
        low = df["low"]
        close = df["close"]
        prev_close = close.shift(1)
        tr = pd.concat(
            [(high - low).abs(), (high - prev_close).abs(), (low - prev_close).abs()],
            axis=1,
        ).max(axis=1)
        return tr.rolling(period).mean()

    def _regime(self, df: pd.DataFrame) -> Tuple[str, Dict[str, float]]:
        close = df["close"]
        ema20 = self._ema(close, 20)
        ema50 = self._ema(close, 50)
        atr14 = self._atr(df, 14)

        last_close = float(close.iloc[-1])
        e20 = float(ema20.iloc[-1])
        e50 = float(ema50.iloc[-1])

        last_atr = (
            float(atr14.iloc[-1]) if pd.notna(atr14.iloc[-1]) else (last_close * 0.003)
        )
        atr_pct = (last_atr / max(1e-9, last_close)) * 100.0
        ema_sep_pct = abs(e20 - e50) / max(1e-9, last_close) * 100.0

        if len(ema20) >= 12:
            slope = float(ema20.iloc[-1] - ema20.iloc[-11])
        else:
            slope = float(ema20.iloc[-1] - ema20.iloc[0])
        slope_pct = abs(slope) / max(1e-9, last_close) * 100.0

        lookback = min(30, len(df))
        if lookback >= 5:
            c = close.iloc[-lookback:]
            e = ema20.iloc[-lookback:]
            above = (c > e).astype(int)
            crosses = int((above.diff().abs().fillna(0)).sum())
        else:
            crosses = 0

        features = {
            "ema_sep_pct": ema_sep_pct,
            "atr_pct": atr_pct,
            "slope_pct": slope_pct,
            "crosses": float(crosses),
        }

        if atr_pct >= 0.55:
            return "volatility", features
        if ema_sep_pct >= 0.12 and slope_pct >= 0.08 and crosses <= 8:
            return "trend", features
        if crosses >= 10 and ema_sep_pct < 0.10:
            return "range", features
        return "neutral", features

    # --- dominance helpers ---
    def _recent_len(self, summary: Dict) -> int:
        r = (summary or {}).get("recent_strategies")
        return len(r) if isinstance(r, list) else 0

    def _dominance_share(self, strategy_key: str, summary: Dict) -> float:
        dom = (summary or {}).get("dominance") or {}
        try:
            v = dom.get(strategy_key, 0.0)
            v = float(v) if v is not None else 0.0
            if v < 0.0:
                v = 0.0
            if v > 1.0:
                v = 1.0
            return v
        except Exception:
            return 0.0

    # --- scoring (POINTS scale) ---
    def _experience_score_points(self, strategy_key: str, summary: Dict) -> float:
        """
        Score in points 0..100.
        """
        summary = summary or {}
        by = summary.get("by_strategy", {}) or {}
        st = by.get(strategy_key, {}) or {}

        trades = int(st.get("trades", 0) or 0)
        winrate = float(st.get("winrate", 0.0) or 0.0)  # 0..1
        pnl_avg = float(st.get("pnl_avg", 0.0) or 0.0)

        if trades < self.min_trades_conf:
            return 50.0

        wr_points = 50.0 + (winrate - 0.50) * 200.0
        wr_points = max(0.0, min(100.0, wr_points))

        pnl_points = 50.0 + (pnl_avg - 2.0) * 10.0
        pnl_points = max(0.0, min(100.0, pnl_points))

        return 0.7 * wr_points + 0.3 * pnl_points

    def pick(
        self,
        df: pd.DataFrame,
        registry: List[StrategyEntry],
        summary: Optional[Dict] = None,
    ) -> PickResult:
        enabled = [e for e in registry if e.enabled]
        if not enabled:
            return PickResult(
                strategy_key="simple_trend_v3_ema_rsi_atr",
                reason="no enabled strategies",
            )

        summary = summary or {}
        regime, feat = self._regime(df)

        prefer_map = {
            "trend": [
                "simple_trend_v3_ema_rsi_atr",
                "trend_pullback_v1",
                "breakout_volatility_v1",
            ],
            "range": [
                "mean_reversion_atr_v1",
                "trend_pullback_v1",
                "simple_trend_v3_ema_rsi_atr",
            ],
            "volatility": [
                "breakout_volatility_v1",
                "simple_trend_v3_ema_rsi_atr",
                "trend_pullback_v1",
            ],
            "neutral": [
                "trend_pullback_v1",
                "simple_trend_v3_ema_rsi_atr",
                "mean_reversion_atr_v1",
            ],
        }

        preferred = prefer_map.get(regime, prefer_map["neutral"])
        avail_keys = {e.key for e in enabled}

        # epsilon exploration: pick random enabled (still respect hard-block AFTER warmup)
        if self.rng.random() < self.explore_eps:
            pool = [e.key for e in enabled]
            pool2 = pool[:]

            # apply hard-block after warmup
            if self._recent_len(summary) >= self.dominance_warmup:
                pool2 = [
                    k
                    for k in pool
                    if self._dominance_share(k, summary) <= self.dominance_threshold
                ]
                if not pool2:
                    pool2 = pool

            k = self.rng.choice(pool2)
            return PickResult(
                strategy_key=k,
                reason=f"explore_eps={self.explore_eps:.2f} regime={regime} feat={feat}",
            )

        candidates = [k for k in preferred if k in avail_keys]
        if not candidates:
            candidates = [e.key for e in enabled]

        # HARD dominance block (after warmup)
        blocked = []
        if self._recent_len(summary) >= self.dominance_warmup:
            filtered = []
            for k in candidates:
                sh = self._dominance_share(k, summary)
                if sh > self.dominance_threshold:
                    blocked.append((k, sh))
                else:
                    filtered.append(k)

            # only apply if we still have at least 1 candidate left
            if filtered:
                candidates = filtered

        scored = []
        for k in candidates:
            s = self._experience_score_points(k, summary)
            share = self._dominance_share(k, summary)

            # small anti-starvation bonus
            if share < 0.20:
                s += 3.0

            scored.append((s, k, share))

        scored.sort(reverse=True, key=lambda x: x[0])
        best_s, best_k, best_share = scored[0]

        return PickResult(
            strategy_key=best_k,
            reason=(
                f"regime={regime} feat={feat} best_score={best_s:.1f} best_share={best_share:.2f} "
                f"candidates={candidates} blocked={blocked}"
            ),
        )
