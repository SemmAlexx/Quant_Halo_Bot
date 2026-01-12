# bot_core/exchange/binance_client_v4.py
import os
import time
from binance.client import Client
from binance.exceptions import BinanceAPIException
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


class BinanceClientWrapperV4:
    """
    V4: OFFLINE cache + rate-limited logs (no spam)
    Interface compatible with BinanceClientWrapper used by trade_engine.
    """

    def __init__(self, settings: Settings):
        self.settings = settings
        self.client = None
        self.available = False

        # ---- V4 additions ----
        self._offline_usdt = _env_float("BINANCE_OFFLINE_USDT", 1000.0)
        self._log_every_sec = _env_int("BINANCE_OFFLINE_LOG_EVERY_SEC", 30)
        self._offline_balance_cache = None
        self._offline_balance_cache_ts = 0.0
        self._offline_cache_ttl = _env_int("BINANCE_OFFLINE_BALANCE_TTL_SEC", 10)

        self._last_offline_balance_log_ts = 0.0
        self._last_offline_ping_log_ts = 0.0
        # ----------------------

        self._init_client()

    def _init_client(self):
        s = self.settings.binance
        try:
            client = Client(
                api_key=s.api_key, api_secret=s.api_secret, testnet=s.use_testnet
            )

            logger.info(
                "Binance client initialized in {} mode",
                "TESTNET" if s.use_testnet else "LIVE",
            )

            # Check API availability
            client.futures_ping()

            self.client = client
            self.available = True
            logger.info("Binance API доступний, працюємо ONLINE")
        except BinanceAPIException as e:
            logger.error(f"Binance API недоступний: {e}")
            logger.warning("Переходимо в OFFLINE режим (без реальних запитів до біржі)")
            self.client = None
            self.available = False
        except Exception as e:
            logger.exception(
                f"Неочікувана помилка при ініціалізації Binance клієнта: {e}"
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
                "ping", "Binance недоступний, ping тільки в логі (OFFLINE)"
            )
            return {"offline": True}
        return self.client.futures_ping()

    def get_futures_balance_raw(self):
        if not self.available or self.client is None:
            now = time.monotonic()

            # cache to avoid recreating objects + avoid spam
            if (
                self._offline_balance_cache is not None
                and (now - self._offline_balance_cache_ts) <= self._offline_cache_ttl
            ):
                return self._offline_balance_cache

            self._rate_limited_log(
                "balance", "Binance недоступний, повертаю фейковий баланс (OFFLINE)"
            )
            bal = [
                {
                    "asset": "USDT",
                    "balance": f"{self._offline_usdt:.8f}",
                    "withdrawAvailable": f"{self._offline_usdt:.8f}",
                }
            ]
            self._offline_balance_cache = bal
            self._offline_balance_cache_ts = now
            return bal

        return self.client.futures_account_balance()

    def get_available_usdt_balance(self) -> float:
        balances = self.get_futures_balance_raw()
        for b in balances:
            if b.get("asset") == "USDT":
                try:
                    return float(b.get("withdrawAvailable", b.get("balance", 0.0)))
                except (TypeError, ValueError):
                    return 0.0
        return 0.0
