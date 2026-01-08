from dataclasses import dataclass
from typing import Literal, Optional

import pandas as pd

Side = Literal["LONG", "SHORT"]


@dataclass
class Signal:
    symbol: str
    side: Side
    strategy: str
    entry_price: float
    stop_price: float
    take_price: float
    leverage: int
    notes: str = ""


def ema(series: pd.Series, span: int) -> pd.Series:
    return series.ewm(span=span, adjust=False).mean()


def rsi(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.rolling(period).mean()
    avg_loss = loss.rolling(period).mean()
    rs = avg_gain / (avg_loss.replace(0, 1e-9))
    return 100 - (100 / (1 + rs))


def atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    high = df["high"]
    low = df["low"]
    close = df["close"]
    prev_close = close.shift(1)

    tr = pd.concat(
        [(high - low).abs(), (high - prev_close).abs(), (low - prev_close).abs()],
        axis=1,
    ).max(axis=1)

    return tr.rolling(period).mean()


class SimpleTrendStrategy:
    """
    Futures v3:
    - trend: EMA20 vs EMA50
    - filter: RSI
    - SL/TP: ATR-based (адаптивно до волатильності)
    """

    name = "simple_trend_v3_ema_rsi_atr"

    def build_signal_from_candles(
        self, symbol: str, df: pd.DataFrame, prefer_side: Optional[str] = None
    ) -> Signal:
        close = df["close"]
        ema20 = ema(close, 20)
        ema50 = ema(close, 50)
        r = rsi(close, 14)
        a = atr(df, 14)

        last_close = float(close.iloc[-1])
        last_ema20 = float(ema20.iloc[-1])
        last_ema50 = float(ema50.iloc[-1])
        last_rsi = float(r.iloc[-1])
        last_atr = float(a.iloc[-1]) if pd.notna(a.iloc[-1]) else (last_close * 0.003)

        # Trend direction
        if last_ema20 > last_ema50 and last_rsi < 70:
            side: Side = "LONG"
            lev = 3
            base_notes = f"EMA20>EMA50 & RSI={last_rsi:.1f} → LONG"
        elif last_ema20 < last_ema50 and last_rsi > 30:
            side = "SHORT"
            lev = 3
            base_notes = f"EMA20<EMA50 & RSI={last_rsi:.1f} → SHORT"
        else:
            side = "LONG" if last_ema20 >= last_ema50 else "SHORT"
            lev = 2
            base_notes = (
                f"Weak trend; EMA20≈EMA50, RSI={last_rsi:.1f} → cautious {side}"
            )

        # Align to scanner if provided
        if prefer_side in ("LONG", "SHORT") and prefer_side != side:
            base_notes += f" | Align scanner={prefer_side}"
            side = prefer_side
            lev = min(lev, 3)

        entry = last_close

        # ATR-based levels (консервативно для futures)
        sl_mult = 1.2
        tp_mult = 2.0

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
            leverage=lev,
            notes=notes,
        )
