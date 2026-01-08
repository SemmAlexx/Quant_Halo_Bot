from dataclasses import dataclass
from typing import List

import pandas as pd
from loguru import logger

from bot_core.data.market_data import CandleRequest, OfflineCSVMarketData


@dataclass
class ScanResult:
    symbol: str
    score: float
    reason: str


def _ema(series: pd.Series, span: int) -> pd.Series:
    return series.ewm(span=span, adjust=False).mean()


def _rsi(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.rolling(period).mean()
    avg_loss = loss.rolling(period).mean()
    rs = avg_gain / (avg_loss.replace(0, 1e-9))
    return 100 - (100 / (1 + rs))


def _atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    high = df["high"]
    low = df["low"]
    close = df["close"]
    prev_close = close.shift(1)

    tr = pd.concat(
        [(high - low).abs(), (high - prev_close).abs(), (low - prev_close).abs()],
        axis=1,
    ).max(axis=1)

    return tr.rolling(period).mean()


class MarketScannerV1:
    """
    OFFLINE scanner:
    - читає свічки з ./data/{SYMBOL}_{TF}.csv
    - рахує простий score на базі:
        - тренд (EMA20 vs EMA50, нормалізований спред)
        - RSI (ближче до 50 = краще для входу, сильні екстрими штрафуємо)
        - ATR% (щоб була волатильність, але не дика)
        - volume (підтвердження)
    """

    def __init__(
        self, market_data: OfflineCSVMarketData, timeframe: str = "1m", limit: int = 500
    ):
        self.md = market_data
        self.timeframe = timeframe
        self.limit = limit

    def scan(self, symbols: List[str], top_k: int = 3) -> List[ScanResult]:
        results: List[ScanResult] = []

        for sym in symbols:
            try:
                df = self.md.load_ohlcv(
                    CandleRequest(
                        symbol=sym, timeframe=self.timeframe, limit=self.limit
                    )
                )
            except FileNotFoundError:
                logger.warning(
                    f"[SCAN] Missing candles CSV for {sym} ({self.timeframe}). Skipping."
                )
                continue
            except Exception as e:
                logger.warning(
                    f"[SCAN] Failed to load candles for {sym}: {e}. Skipping."
                )
                continue

            if len(df) < 60:
                logger.warning(f"[SCAN] Not enough candles for {sym}. Skipping.")
                continue

            close = df["close"]
            vol = df["volume"]

            ema20 = _ema(close, 20)
            ema50 = _ema(close, 50)
            rsi14 = _rsi(close, 14)
            atr14 = _atr(df, 14)

            last_close = float(close.iloc[-1])
            last_ema20 = float(ema20.iloc[-1])
            last_ema50 = float(ema50.iloc[-1])
            last_rsi = float(rsi14.iloc[-1])
            last_atr = float(atr14.iloc[-1]) if pd.notna(atr14.iloc[-1]) else 0.0

            # Trend component (normalized)
            trend_spread = (last_ema20 - last_ema50) / max(
                last_close, 1e-9
            )  # ~percentage
            trend_score = abs(trend_spread) * 100.0  # convert to easier scale

            # RSI component: prefer near 50, penalize extremes
            rsi_dist = abs(last_rsi - 50.0)
            rsi_score = max(
                0.0, 25.0 - rsi_dist
            )  # max 25 when rsi=50, 0 when rsi >=75 or <=25

            # ATR component: ATR% moderate is good
            atr_pct = (last_atr / max(last_close, 1e-9)) * 100.0
            # reward 0.3%..1.2%, penalize too low or too high
            if 0.3 <= atr_pct <= 1.2:
                atr_score = 20.0
            elif atr_pct < 0.3:
                atr_score = max(0.0, atr_pct / 0.3) * 20.0
            else:
                atr_score = max(0.0, 1.5 - atr_pct) * 20.0  # drops after 1.2

            # Volume component: last volume vs median
            med_vol = float(vol.tail(200).median())
            last_vol = float(vol.iloc[-1])
            vol_ratio = (last_vol / med_vol) if med_vol > 0 else 1.0
            vol_score = min(
                15.0, max(0.0, (vol_ratio - 0.8) * 10.0)
            )  # mild reward if above typical

            score = float(trend_score + rsi_score + atr_score + vol_score)

            direction = "BULL" if trend_spread > 0 else "BEAR"
            reason = (
                f"{direction} | EMA20-EMA50={trend_spread*100:.2f}% | RSI={last_rsi:.1f} | "
                f"ATR%={atr_pct:.2f} | VolRatio={vol_ratio:.2f} | Score={score:.1f}"
            )

            results.append(ScanResult(symbol=sym, score=score, reason=reason))

        results.sort(key=lambda x: x.score, reverse=True)
        return results[:top_k]
