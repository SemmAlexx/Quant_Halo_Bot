from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import os
import pandas as pd
from loguru import logger


# -----------------------------
# Models
# -----------------------------
@dataclass
class CandleRequest:
    symbol: str
    timeframe: str = "1m"  # examples: 1m, 3m, 5m, 15m, 1h, 4h, 1d
    limit: int = 500


# -----------------------------
# Interface
# -----------------------------
class MarketData(Protocol):
    def load_ohlcv(self, req: CandleRequest) -> pd.DataFrame: ...


# -----------------------------
# OFFLINE CSV
# -----------------------------
class OfflineCSVMarketData:
    """
    Читає свічки з ./data/{SYMBOL}_{TF}.csv
    Формат CSV:
    timestamp,open,high,low,close,volume
    """

    def __init__(self, data_dir: str = "data"):
        self.data_dir = Path(data_dir)

    def load_ohlcv(self, req: CandleRequest) -> pd.DataFrame:
        path = self.data_dir / f"{req.symbol}_{req.timeframe}.csv"
        if not path.exists():
            raise FileNotFoundError(f"CSV not found: {path}")

        df = pd.read_csv(path)

        for col in ["open", "high", "low", "close", "volume"]:
            df[col] = pd.to_numeric(df[col], errors="coerce")
        df["timestamp"] = pd.to_numeric(df["timestamp"], errors="coerce")

        df = df.dropna().reset_index(drop=True)

        if len(df) > req.limit:
            df = df.iloc[-req.limit :].reset_index(drop=True)

        logger.info(
            f"Loaded OFFLINE candles: {req.symbol} {req.timeframe} rows={len(df)}"
        )
        return df


# -----------------------------
# ONLINE Bybit (v5)
# -----------------------------
_BYBIT_INTERVAL_MAP = {
    "1m": "1",
    "3m": "3",
    "5m": "5",
    "15m": "15",
    "30m": "30",
    "1h": "60",
    "2h": "120",
    "4h": "240",
    "6h": "360",
    "12h": "720",
    "1d": "D",
}


def _tf_to_bybit_interval(tf: str) -> str:
    tf = (tf or "").strip()
    if tf in _BYBIT_INTERVAL_MAP:
        return _BYBIT_INTERVAL_MAP[tf]
    tf2 = tf.replace("min", "m")
    if tf2 in _BYBIT_INTERVAL_MAP:
        return _BYBIT_INTERVAL_MAP[tf2]
    raise ValueError(
        f"Unsupported timeframe for Bybit: {tf} (use 1m/5m/15m/1h/4h/1d etc.)"
    )


class BybitAPIKlinesMarketData:
    """
    ONLINE джерело: бере klines з Bybit API через клієнт (BybitClientWrapperV4).

    Підтримує 2 режими:
      1) звичайний: client.get_kline(... limit<=1000)
      2) пейджинг: якщо req.limit > 1000 і клієнт має get_klines_paged(), то беремо 1200/2000/... без обрізання до 1000

    Повертає DataFrame з колонками:
      timestamp, open, high, low, close, volume
    де timestamp у мілісекундах (як у Bybit v5).
    """

    def __init__(self, client, category: str = "linear"):
        self.client = client
        self.category = category

    def _call_kline(self, symbol: str, interval: str, limit: int) -> dict:
        # різні версії клієнта можуть називатись по-різному
        for fn_name in ("get_kline", "get_klines", "kline", "klines"):
            if hasattr(self.client, fn_name):
                fn = getattr(self.client, fn_name)
                return fn(
                    symbol=symbol,
                    interval=interval,
                    limit=limit,
                    category=self.category,
                )
        raise AttributeError(
            "Bybit client has no kline method (expected get_kline/get_klines/kline/klines)."
        )

    def _call_kline_paged_rows(self, symbol: str, tf: str, limit: int) -> list:
        """
        Використовує BybitClientWrapperV4.get_klines_paged, якщо доступно.
        Повертає raw rows list: [[ts, o, h, l, c, v, ...], ...]
        """
        if hasattr(self.client, "get_klines_paged"):
            fn = getattr(self.client, "get_klines_paged")
            return fn(symbol=symbol, tf=tf, limit=int(limit), category=self.category)
        return []

    def load_ohlcv(self, req: CandleRequest) -> pd.DataFrame:
        interval = _tf_to_bybit_interval(req.timeframe)

        # ✅ ВАЖЛИВО: якщо треба більше 1000 — беремо через paging
        rows = []
        if int(req.limit) > 1000:
            rows = self._call_kline_paged_rows(
                req.symbol, req.timeframe, int(req.limit)
            )

        if rows:
            # rows уже list-of-lists
            df = pd.DataFrame(
                rows,
                columns=[
                    "timestamp",
                    "open",
                    "high",
                    "low",
                    "close",
                    "volume",
                    "turnover",
                ],
            )
        else:
            raw = self._call_kline(req.symbol, interval, int(req.limit))
            rows2 = (((raw or {}).get("result") or {}).get("list")) or []
            if not rows2:
                raise RuntimeError(
                    f"Bybit klines empty for {req.symbol} tf={req.timeframe} limit={req.limit}: {raw}"
                )
            df = pd.DataFrame(
                rows2,
                columns=[
                    "timestamp",
                    "open",
                    "high",
                    "low",
                    "close",
                    "volume",
                    "turnover",
                ],
            )

        # types
        df["timestamp"] = pd.to_numeric(df["timestamp"], errors="coerce")
        for col in ["open", "high", "low", "close", "volume"]:
            df[col] = pd.to_numeric(df[col], errors="coerce")

        df = df.dropna(
            subset=["timestamp", "open", "high", "low", "close", "volume"]
        ).copy()
        df = df.sort_values("timestamp").reset_index(drop=True)

        # keep only required columns
        df = df[["timestamp", "open", "high", "low", "close", "volume"]]

        # if still longer than req.limit (на всяк випадок)
        if len(df) > int(req.limit):
            df = df.iloc[-int(req.limit) :].reset_index(drop=True)

        logger.info(
            f"Loaded ONLINE candles: {req.symbol} {req.timeframe} rows={len(df)}"
        )
        return df


# -----------------------------
# AUTO selector (ONLINE if available else CSV)
# -----------------------------
class AutoMarketData:
    """
    Автоматичний вибір джерела:
      - якщо client.available=True і немає явного OFFLINE/PAPER → Bybit API
      - інакше → CSV

    Керується env:
      MARKET_MODE = "auto" | "online" | "offline"
    """

    def __init__(self, client=None, data_dir: str = "data", category: str = "linear"):
        self.client = client
        self.offline = OfflineCSVMarketData(data_dir)
        self.online = (
            BybitAPIKlinesMarketData(client, category=category)
            if client is not None
            else None
        )

    def load_ohlcv(self, req: CandleRequest) -> pd.DataFrame:
        mode = (os.getenv("MARKET_MODE") or "auto").strip().lower()

        client_available = bool(getattr(self.client, "available", False))
        can_online = (self.online is not None) and client_available

        if mode == "online":
            use_online = True
        elif mode == "offline":
            use_online = False
        else:
            use_online = can_online

        if use_online:
            try:
                return self.online.load_ohlcv(req)  # type: ignore[union-attr]
            except Exception as e:
                logger.warning(
                    f"ONLINE market data failed ({e}); fallback to OFFLINE CSV."
                )
                return self.offline.load_ohlcv(req)

        return self.offline.load_ohlcv(req)
