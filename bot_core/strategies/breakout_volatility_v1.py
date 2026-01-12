from dataclasses import dataclass
from typing import Optional

import pandas as pd

from bot_core.strategies.simple_trend_v3 import Signal, Side, atr


@dataclass
class BOParams:
    lookback: int = 20
    atr_len: int = 14
    min_atr_pct: float = 0.002  # ATR/price threshold
    tp_atr_mult: float = 1.6
    sl_atr_mult: float = 1.0
    leverage: int = 3
    leverage_weak: int = 2


class BreakoutVolatilityStrategyV1:
    """
    Breakout:
    - пробій high/low за lookback
    - фільтр волатильності ATR/price
    - TP/SL від ATR
    """

    name = "breakout_volatility_v1"

    def __init__(self, params: Optional[BOParams] = None):
        self.p = params or BOParams()

    def build_signal_from_candles(
        self, symbol: str, df: pd.DataFrame, prefer_side: Optional[str] = None
    ) -> Signal:
        high = df["high"]
        low = df["low"]
        close = df["close"]

        a = atr(df, self.p.atr_len)
        last_close = float(close.iloc[-1])
        last_atr = float(a.iloc[-1]) if pd.notna(a.iloc[-1]) else (last_close * 0.003)
        atr_pct = last_atr / max(last_close, 1e-9)

        lb = max(self.p.lookback, 3)
        # exclude last bar for breakout levels
        hh = float(high.iloc[-lb:-1].max())
        ll = float(low.iloc[-lb:-1].min())

        # breakout detection
        if last_close > hh:
            side: Side = "LONG"
            base_notes = f"BO: close>{lb}bar HH ({last_close:.6f}>{hh:.6f}) -> LONG"
        elif last_close < ll:
            side = "SHORT"
            base_notes = f"BO: close<{lb}bar LL ({last_close:.6f}<{ll:.6f}) -> SHORT"
        else:
            # no clear breakout -> default to prefer_side if any, else lean to range mid
            side = "LONG" if last_close >= (hh + ll) / 2 else "SHORT"
            base_notes = (
                f"BO weak: no breakout (HH={hh:.6f}, LL={ll:.6f}) -> cautious {side}"
            )

        lev = self.p.leverage if atr_pct >= self.p.min_atr_pct else self.p.leverage_weak
        base_notes += f" | ATR%={atr_pct:.4f} (min {self.p.min_atr_pct:.4f})"

        # Align to scanner
        if prefer_side in ("LONG", "SHORT") and prefer_side != side:
            base_notes += f" | Align scanner={prefer_side}"
            side = prefer_side  # type: ignore
            lev = min(lev, 3)

        entry = last_close
        sl_mult = self.p.sl_atr_mult
        tp_mult = self.p.tp_atr_mult

        if side == "LONG":
            stop = entry - sl_mult * last_atr
            take = entry + tp_mult * last_atr
        else:
            stop = entry + sl_mult * last_atr
            take = entry - tp_mult * last_atr

        notes = f"{base_notes} | ATR={last_atr:.6f} (SLx{sl_mult}, TPx{tp_mult})"
        return Signal(
            symbol=symbol,
            side=side,
            strategy=self.name,
            entry_price=entry,
            stop_price=float(stop),
            take_price=float(take),
            leverage=int(lev),
            notes=notes,
        )
