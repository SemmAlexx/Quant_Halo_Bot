from dataclasses import dataclass
from typing import List

import pandas as pd

from bot_core.data.market_data import CandleRequest, MarketData
from bot_core.data.resample_v2 import resample_ohlcv

__version__ = "2.1"


@dataclass
class ScanResult:
    symbol: str
    score: float
    reason: str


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


class MarketScannerV2:
    """
    15m-aware scanner:
    - load 1m candles (NEED >= 1200 to get >= 80 x 15m candles)
    - resample -> 15m
    - compute EMA20/EMA50, RSI14, ATR%, VolRatio on 15m
    - output score + direction
    """

    def __init__(self, md: MarketData, limit_1m: int = 1200, tf: str = "15min"):
        self.md = md
        # ✅ критично: не менше 1200, інакше 15m свічок буде <80
        self.limit_1m = max(1200, int(limit_1m))
        self.tf = tf

    def scan(self, symbols: List[str], top_k: int = 10) -> List[ScanResult]:
        out: List[ScanResult] = []

        for sym in symbols:
            try:
                df_1m = self.md.load_ohlcv(
                    CandleRequest(symbol=sym, timeframe="1m", limit=self.limit_1m)
                )

                # safeguard: якщо біржа повернула менше 1200, це майже гарантовано дасть <80 на 15m
                if len(df_1m) < 1100:
                    continue

                df = resample_ohlcv(df_1m, self.tf)

                # ✅ потрібно мінімум 80 свічок 15m для стабільних EMA/RSI/ATR/vol
                if len(df) < 80:
                    continue

                close = df["close"]
                e20 = float(ema(close, 20).iloc[-1])
                e50 = float(ema(close, 50).iloc[-1])
                ema_diff_pct = ((e20 - e50) / (e50 if e50 else 1.0)) * 100.0

                rr = float(rsi(close, 14).iloc[-1])
                aa = float(atr(df, 14).iloc[-1])
                last_close = float(close.iloc[-1]) if len(close) else 0.0
                atr_pct = (aa / last_close) * 100.0 if last_close else 0.0

                vol = df["volume"]
                vol_avg = (
                    float(vol.rolling(20).mean().iloc[-1])
                    if len(vol) >= 20
                    else float(vol.mean())
                )
                vol_ratio = float(vol.iloc[-1]) / (vol_avg if vol_avg else 1.0)

                direction = "BULL" if ema_diff_pct >= 0 else "BEAR"

                score = 50.0
                score += min(15.0, abs(ema_diff_pct) * 40.0)  # trend strength
                score += min(15.0, max(0.0, (vol_ratio - 1.0) * 8.0))  # volume impulse

                if 40 <= rr <= 60:
                    score += 10.0
                elif rr < 30 or rr > 70:
                    score -= 10.0

                if 0.25 <= atr_pct <= 0.8:
                    score += 5.0
                else:
                    score -= 3.0

                reason = (
                    f"{direction} | TF=15m | EMA20-EMA50={ema_diff_pct:.2f}% | "
                    f"RSI={rr:.1f} | ATR%={atr_pct:.2f} | VolRatio={vol_ratio:.2f} | Score={score:.1f}"
                )
                out.append(ScanResult(sym, score, reason))

            except Exception:
                # сканер не має падати через один символ
                continue

        out.sort(key=lambda x: x.score, reverse=True)
        return out[:top_k]
