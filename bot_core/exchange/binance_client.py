# bot_core/exchange/bybit_client_v4.py
import os
import time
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


class BybitClientWrapperV4:
    """
    Bybit V4: OFFLINE cache + rate-limited logs (no spam)
    Interface compatible with the client used by trade_engine:
      - available (bool)
      - ping()
      - get_available_usdt_balance()
    """

    def __init__(self, settings: Settings):
        self.settings = settings
        self.client = None
        self.available = False

        # ---- V4 additions (same idea as BinanceClientWrapperV4) ----
        self._offline_usdt = _env_float("BYBIT_OFFLINE_USDT", 1000.0)
        self._log_every_sec = _env_int("BYBIT_OFFLINE_LOG_EVERY_SEC", 30)
        self._offline_balance_cache = None
        self._offline_balance_cache_ts = 0.0
        self._offline_cache_ttl = _env_int("BYBIT_OFFLINE_BALANCE_TTL_SEC", 10)

        self._last_offline_balance_log_ts = 0.0
        self._last_offline_ping_log_ts = 0.0
        # -----------------------------------------------------------

        self._init_client()

    def _init_client(self):
        # Settings structure currently says "binance", we won't touch it here.
        # We'll read Bybit keys from env to keep migration minimal.
        api_key = os.getenv("BYBIT_API_KEY", "") or os.getenv("API_KEY", "")
        api_secret = os.getenv("BYBIT_API_SECRET", "") or os.getenv("API_SECRET", "")
        testnet = os.getenv("BYBIT_TESTNET", "true").lower() == "true"

        if not api_key or not api_secret:
            logger.warning(
                "Bybit keys missing -> OFFLINE mode (no real exchange calls)."
            )
            self.client = None
            self.available = False
            return

        try:
            # pybit unified trading
            from pybit.unified_trading import HTTP

            client = HTTP(
                testnet=testnet,
                api_key=api_key,
                api_secret=api_secret,
            )

            logger.info(
                "Bybit client initialized in {} mode",
                "TESTNET" if testnet else "LIVE",
            )

            # Check API availability (server time is stable)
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

            # cache to avoid recreating objects + avoid spam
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

        # Unified account (recommended). If your account uses different type, we’ll adjust later.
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
