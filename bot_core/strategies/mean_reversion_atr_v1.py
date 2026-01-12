from dataclasses import dataclass
from typing import Optional, Literal

import pandas as pd

from bot_core.strategies.simple_trend_v3 import Signal, Side, ema, rsi, atr


@dataclass
class MRParams:
    ema_len: int = 50
    rsi_len: int = 14
    rsi_buy: float = 35.0  # oversold -> long
    rsi_sell: float = 65.0  # overbought -> short
    atr_len: int = 14
    entry_atr_mult: float = 0.6  # distance from EMA in ATR units
    sl_atr_mult: float = 1.0
    tp_atr_mult: float = 1.2
    leverage_strong: int = 3
    leverage_weak: int = 2


class MeanReversionATRStrategyV1:
    """
    Mean-reversion:
    - ціна далеко від EMA (в ATR) + RSI крайній
    - TP/SL від ATR
    """

    name = "mean_reversion_atr_v1"

    def __init__(self, params: Optional[MRParams] = None):
        self.p = params or MRParams()

    def build_signal_from_candles(
        self, symbol: str, df: pd.DataFrame, prefer_side: Optional[str] = None
    ) -> Signal:
        close = df["close"]
        e = ema(close, self.p.ema_len)
        r = rsi(close, self.p.rsi_len)
        a = atr(df, self.p.atr_len)

        last_close = float(close.iloc[-1])
        last_ema = float(e.iloc[-1])
        last_rsi = float(r.iloc[-1])
        last_atr = float(a.iloc[-1]) if pd.notna(a.iloc[-1]) else (last_close * 0.003)

        dist_atr = (last_close - last_ema) / max(last_atr, 1e-9)

        # Core MR logic
        strong = False
        if dist_atr <= -self.p.entry_atr_mult and last_rsi <= self.p.rsi_buy:
            side: Side = "LONG"
            strong = True
            base_notes = f"MR: price below EMA by {dist_atr:.2f} ATR & RSI={last_rsi:.1f} -> LONG"
        elif dist_atr >= self.p.entry_atr_mult and last_rsi >= self.p.rsi_sell:
            side = "SHORT"
            strong = True
            base_notes = f"MR: price above EMA by {dist_atr:.2f} ATR & RSI={last_rsi:.1f} -> SHORT"
        else:
            # weak / neutral: lean towards reverting to EMA (sign of dist)
            side = "LONG" if dist_atr < 0 else "SHORT"
            base_notes = f"MR weak: dist={dist_atr:.2f} ATR, RSI={last_rsi:.1f} -> cautious {side}"

        lev = self.p.leverage_strong if strong else self.p.leverage_weak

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

        notes = f"{base_notes} | EMA{self.p.ema_len}={last_ema:.6f} ATR={last_atr:.6f} (SLx{sl_mult}, TPx{tp_mult})"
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
