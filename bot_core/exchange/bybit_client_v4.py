# bot_core/exchange/bybit_client_v4.py
from __future__ import annotations

import os
import time
from typing import Any, Dict, List, Optional

from loguru import logger

from bot_core.config.settings import Settings


def _env_float(name: str, default: float) -> float:
    v = os.getenv(name)
    if v is None or v == "":
        return default
    try:
        return float(v)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    v = os.getenv(name)
    if v is None or v == "":
        return default
    try:
        return int(v)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    """Accepts: 1/0, true/false, yes/no, on/off (case-insensitive)"""
    v = os.getenv(name)
    if v is None or v == "":
        return default
    s = str(v).strip().lower()
    if s in ("1", "true", "yes", "y", "on"):
        return True
    if s in ("0", "false", "no", "n", "off"):
        return False
    return default


class BybitClientWrapperV4:
    """
    Bybit Wrapper V4:
      - OFFLINE cache + rate-limited logs
      - ONLINE uses pybit unified_trading.HTTP

    Used by bot:
      - available (bool)
      - ping()
      - get_available_usdt_balance()

    For MarketData:
      - get_kline(category=..., symbol=..., interval=..., limit=..., start=..., end=...)
        accepts 'interval' kwarg (pybit-compatible) and returns raw dict.

    Also provides:
      - get_klines_paged(...) to fetch >1000 candles via pagination
    """

    def __init__(self, settings: Settings):
        self.settings = settings
        self.client = None
        self.available = False

        # ---- OFFLINE additions ----
        self._offline_usdt = _env_float("BYBIT_OFFLINE_USDT", 1000.0)
        self._log_every_sec = _env_int("BYBIT_OFFLINE_LOG_EVERY_SEC", 30)
        self._offline_balance_cache = None
        self._offline_balance_cache_ts = 0.0
        self._offline_cache_ttl = _env_int("BYBIT_OFFLINE_BALANCE_TTL_SEC", 10)

        self._last_offline_balance_log_ts = 0.0
        self._last_offline_ping_log_ts = 0.0
        self._last_offline_klines_log_ts = 0.0
        # --------------------------

        self._init_client()

    # -------------------------------
    # Timeframe helpers
    # -------------------------------
    @staticmethod
    def tf_to_interval(tf: str) -> str:
        """
        Convert common timeframe strings to Bybit V5 'interval'.
        Bybit expects interval like: "1","3","5","15","60","120","240","D",...
        """
        t = (tf or "").strip().lower()
        mapping = {
            "1m": "1",
            "3m": "3",
            "5m": "5",
            "15m": "15",
            "15min": "15",
            "30m": "30",
            "1h": "60",
            "60m": "60",
            "2h": "120",
            "4h": "240",
            "6h": "360",
            "12h": "720",
            "1d": "D",
            "d": "D",
        }
        if t in mapping:
            return mapping[t]

        # tolerate "15minutes"/"15min" variations
        t2 = t.replace("minutes", "min").replace("minute", "min")
        t2 = t2.replace("min", "m")
        if t2 in mapping:
            return mapping[t2]

        # if someone passed "1" already, or unknown -> return as-is
        return t

    # -------------------------------
    # Init client
    # -------------------------------
    def _init_client(self):
        api_key = os.getenv("BYBIT_API_KEY", "")
        api_secret = os.getenv("BYBIT_API_SECRET", "")
        testnet = _env_bool("BYBIT_TESTNET", False)

        if not api_key or not api_secret:
            logger.warning(
                "Bybit keys missing -> OFFLINE mode (no real exchange calls)."
            )
            self.client = None
            self.available = False
            return

        try:
            from pybit.unified_trading import HTTP

            client = HTTP(testnet=testnet, api_key=api_key, api_secret=api_secret)

            logger.info(
                "Bybit client initialized in {} mode",
                "TESTNET" if testnet else "LIVE",
            )

            # reachability check
            client.get_server_time()

            self.client = client
            self.available = True
            logger.info("Bybit API доступний, працюємо ONLINE")
        except Exception as e:
            logger.exception(
                f"Неочікувана помилка при ініціалізації Bybit клієнта: {e}"
            )
            self.client = None
            self.available = False

    # -------------------------------
    # Rate-limited logs (OFFLINE)
    # -------------------------------
    def _rate_limited_log(self, kind: str, msg: str):
        now = time.monotonic()
        if kind == "balance":
            if now - self._last_offline_balance_log_ts >= self._log_every_sec:
                logger.warning(msg)
                self._last_offline_balance_log_ts = now
        elif kind == "ping":
            if now - self._last_offline_ping_log_ts >= self._log_every_sec:
                logger.warning(msg)
                self._last_offline_ping_log_ts = now
        elif kind == "klines":
            if now - self._last_offline_klines_log_ts >= self._log_every_sec:
                logger.warning(msg)
                self._last_offline_klines_log_ts = now

    # ----------------- BASIC METHODS -----------------
    def ping(self):
        if not self.available or self.client is None:
            self._rate_limited_log(
                "ping", "Bybit недоступний, ping тільки в логі (OFFLINE)"
            )
            return {"offline": True}
        return self.client.get_server_time()

    def get_wallet_balance_raw(self):
        if not self.available or self.client is None:
            now = time.monotonic()

            if (
                self._offline_balance_cache is not None
                and (now - self._offline_balance_cache_ts) <= self._offline_cache_ttl
            ):
                return self._offline_balance_cache

            self._rate_limited_log(
                "balance", "Bybit недоступний, повертаю фейковий баланс (OFFLINE)"
            )
            bal = {
                "result": {
                    "list": [
                        {
                            "coin": [
                                {
                                    "coin": "USDT",
                                    "walletBalance": str(self._offline_usdt),
                                    "availableToWithdraw": str(self._offline_usdt),
                                }
                            ]
                        }
                    ]
                }
            }
            self._offline_balance_cache = bal
            self._offline_balance_cache_ts = now
            return bal

        return self.client.get_wallet_balance(accountType="UNIFIED")

    def get_available_usdt_balance(self) -> float:
        raw = self.get_wallet_balance_raw()
        try:
            result = raw.get("result") or {}
            lst = result.get("list") or []
            if not lst:
                return 0.0
            coins = lst[0].get("coin") or []
            for c in coins:
                if c.get("coin") == "USDT":
                    v = c.get("availableToWithdraw") or c.get("walletBalance") or "0"
                    return float(v)
        except Exception:
            return 0.0
        return 0.0

    # ----------------- MARKET DATA (KLINES) -----------------
    def get_kline(self, **kwargs) -> Dict[str, Any]:
        """
        Wrapper over pybit HTTP.get_kline(**kwargs)

        Expected kwargs:
          category, symbol, interval, limit, (optional) start, end

        Also accepts:
          timeframe/tf -> will be converted to interval if interval missing.
        """
        if not self.available or self.client is None:
            self._rate_limited_log(
                "klines", "Bybit недоступний, get_kline OFFLINE (нема API)."
            )
            return {"retCode": -1, "retMsg": "OFFLINE", "result": {"list": []}}

        category = kwargs.get("category", "linear")
        symbol = kwargs.get("symbol")
        interval = kwargs.get("interval")
        if interval is None:
            tf = kwargs.get("timeframe") or kwargs.get("tf") or "1m"
            interval = self.tf_to_interval(str(tf))

        limit = int(kwargs.get("limit", 200))
        start = kwargs.get("start") or kwargs.get("startTime")
        end = kwargs.get("end") or kwargs.get("endTime")

        params: Dict[str, Any] = {
            "category": category,
            "symbol": symbol,
            "interval": str(interval),
            "limit": limit,
        }
        if start is not None:
            params["start"] = start
        if end is not None:
            params["end"] = end

        return self.client.get_kline(**params)

    def get_klines_paged(
        self,
        symbol: str,
        tf: str = "1m",
        limit: int = 1200,
        category: str = "linear",
        max_pages: int = 10,
        sleep_sec: float = 0.12,
    ) -> List[List[Any]]:
        """
        Paged klines fetch for Bybit V5 (pybit). Returns raw rows:
          [[startTime, open, high, low, close, volume, turnover], ...]
        """
        if not self.available or self.client is None:
            self._rate_limited_log(
                "klines", "Bybit недоступний, get_klines_paged OFFLINE."
            )
            return []

        interval = self.tf_to_interval(tf)
        want = int(limit)
        if want <= 0:
            return []

        all_rows: List[List[Any]] = []
        end_ms: Optional[int] = None

        page_size = 1000 if want > 1000 else want

        for _ in range(int(max_pages)):
            take = min(page_size, want - len(all_rows))
            if take <= 0:
                break

            params: Dict[str, Any] = {
                "category": category,
                "symbol": symbol,
                "interval": str(interval),
                "limit": int(take),
            }
            if end_ms is not None:
                params["end"] = int(end_ms)

            resp = self.client.get_kline(**params)
            if not isinstance(resp, dict) or resp.get("retCode") != 0:
                break

            rows = (resp.get("result") or {}).get("list") or []
            if not rows:
                break

            try:
                rows_ll = [list(r) for r in rows]
            except Exception:
                break

            all_rows.extend(rows_ll)

            try:
                # Bybit often returns newest->oldest; last row is oldest in this batch
                oldest_ts = int(rows_ll[-1][0])
                end_ms = oldest_ts - 1
            except Exception:
                break

            if sleep_sec and sleep_sec > 0:
                time.sleep(float(sleep_sec))

            if len(all_rows) >= want:
                break

        return all_rows[:want]

    def get_klines(
        self,
        symbol: str,
        timeframe: str = "1m",
        limit: int = 500,
        *,
        category: str = "linear",
    ) -> List[Dict[str, Any]]:
        """
        Normalized OHLCV list:
          {'timestamp': ms, 'open':float,'high':float,'low':float,'close':float,'volume':float}
        """
        if not self.available or self.client is None:
            self._rate_limited_log(
                "klines", "Bybit недоступний, get_klines OFFLINE (нема API)."
            )
            raise RuntimeError("Bybit client not available")

        rows = self.get_klines_paged(
            symbol=symbol,
            tf=timeframe,
            limit=int(limit),
            category=category,
            max_pages=10,
            sleep_sec=0.05,
        )
        if not rows:
            return []

        out: List[Dict[str, Any]] = []
        for r in rows:
            try:
                ts = int(r[0])
                out.append(
                    {
                        "timestamp": ts,
                        "open": float(r[1]),
                        "high": float(r[2]),
                        "low": float(r[3]),
                        "close": float(r[4]),
                        "volume": float(r[5]),
                    }
                )
            except Exception:
                continue

        out.sort(key=lambda x: x["timestamp"])
        if len(out) > limit:
            out = out[-limit:]
        return out


# --- Backward-compatible alias ---
try:
    BinanceClientWrapperV4
except NameError:
    BinanceClientWrapperV4 = BybitClientWrapperV4
