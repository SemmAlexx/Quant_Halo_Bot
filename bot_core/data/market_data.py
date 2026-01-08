from dataclasses import dataclass
from pathlib import Path

import pandas as pd
from loguru import logger


@dataclass
class CandleRequest:
    symbol: str
    timeframe: str = "1m"
    limit: int = 500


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
