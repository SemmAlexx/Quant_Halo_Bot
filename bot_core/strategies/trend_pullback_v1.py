from dataclasses import dataclass
from typing import Optional

import pandas as pd

from bot_core.strategies.simple_trend_v3 import Signal, Side, ema, rsi, atr


@dataclass
class TPBParams:
    fast_ema: int = 20
    slow_ema: int = 50
    rsi_len: int = 14
    # pullback thresholds (в тренді шукаємо "відкат", не перекуп/перепрод)
    rsi_pullback_long_max: float = 55.0
    rsi_pullback_short_min: float = 45.0
    atr_len: int = 14
    tp_atr_mult: float = 2.0
    sl_atr_mult: float = 1.2
    leverage: int = 3
    leverage_weak: int = 2


class TrendPullbackStrategyV1:
    """
    Trend + pullback:
    - EMAfast vs EMAslow визначає тренд
    - беремо вхід по тренду, коли RSI повернувся ближче до нейтрального (pullback)
    - TP/SL від ATR
    """

    name = "trend_pullback_v1"

    def __init__(self, params: Optional[TPBParams] = None):
        self.p = params or TPBParams()

    def build_signal_from_candles(
        self, symbol: str, df: pd.DataFrame, prefer_side: Optional[str] = None
    ) -> Signal:
        close = df["close"]
        e_fast = ema(close, self.p.fast_ema)
        e_slow = ema(close, self.p.slow_ema)
        r = rsi(close, self.p.rsi_len)
        a = atr(df, self.p.atr_len)

        last_close = float(close.iloc[-1])
        last_fast = float(e_fast.iloc[-1])
        last_slow = float(e_slow.iloc[-1])
        last_rsi = float(r.iloc[-1])
        last_atr = float(a.iloc[-1]) if pd.notna(a.iloc[-1]) else (last_close * 0.003)

        strong = False
        if last_fast > last_slow:
            # uptrend; prefer long, but wait for pullback (RSI not too high)
            side: Side = "LONG"
            if last_rsi <= self.p.rsi_pullback_long_max:
                strong = True
                base_notes = f"TPB: uptrend EMA{self.p.fast_ema}>{self.p.slow_ema} & RSI={last_rsi:.1f} (pullback ok) -> LONG"
            else:
                base_notes = (
                    f"TPB weak: uptrend but RSI={last_rsi:.1f} too hot -> cautious LONG"
                )
        elif last_fast < last_slow:
            side = "SHORT"
            if last_rsi >= self.p.rsi_pullback_short_min:
                strong = True
                base_notes = f"TPB: downtrend EMA{self.p.fast_ema}<{self.p.slow_ema} & RSI={last_rsi:.1f} (pullback ok) -> SHORT"
            else:
                base_notes = f"TPB weak: downtrend but RSI={last_rsi:.1f} too low -> cautious SHORT"
        else:
            side = "LONG"
            base_notes = (
                f"TPB weak: EMAfast≈EMAslow, RSI={last_rsi:.1f} -> cautious LONG"
            )

        lev = self.p.leverage if strong else self.p.leverage_weak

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

        notes = f"{base_notes} | EMAf={last_fast:.6f} EMAs={last_slow:.6f} ATR={last_atr:.6f} (SLx{sl_mult}, TPx{tp_mult})"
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
