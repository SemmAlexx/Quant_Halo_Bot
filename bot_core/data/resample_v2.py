import pandas as pd

__version__ = "2.0"


def resample_ohlcv(df: pd.DataFrame, timeframe: str = "15min") -> pd.DataFrame:
    """
    timeframe examples:
      "15min", "60min", "1H"
    Expects columns: timestamp(ms), open, high, low, close, volume
    """
    d = df.copy()
    d["dt"] = pd.to_datetime(d["timestamp"], unit="ms", utc=True)
    d = d.set_index("dt")

    out = pd.DataFrame()
    out["open"] = d["open"].resample(timeframe).first()
    out["high"] = d["high"].resample(timeframe).max()
    out["low"] = d["low"].resample(timeframe).min()
    out["close"] = d["close"].resample(timeframe).last()
    out["volume"] = d["volume"].resample(timeframe).sum()

    out = out.dropna().reset_index()
    out["timestamp"] = (out["dt"].astype("int64") // 10**6).astype("int64")
    out = out.drop(columns=["dt"])
    return out
