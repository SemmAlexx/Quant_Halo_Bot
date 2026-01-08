from binance.client import Client
from binance.exceptions import BinanceAPIException
from loguru import logger

from bot_core.config.settings import Settings


class BinanceClientWrapper:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.client = None
        self.available = False

        self._init_client()

    def _init_client(self):
        s = self.settings.binance

        try:
            client = Client(
                api_key=s.api_key, api_secret=s.api_secret, testnet=s.use_testnet
            )

            if s.use_testnet:
                logger.info("Binance client initialized in TESTNET mode")
            else:
                logger.info("Binance client initialized in LIVE mode")

            # Перевіряємо доступність API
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

    def ping(self):
        if not self.available or self.client is None:
            logger.warning("Binance недоступний, ping тільки в логі (OFFLINE)")
            return {"offline": True}
        return self.client.futures_ping()

    def get_futures_balance_raw(self):
        if not self.available or self.client is None:
            logger.warning("Binance недоступний, повертаю фейковий баланс (OFFLINE)")
            return [{"asset": "USDT", "balance": "1000", "withdrawAvailable": "1000"}]
        return self.client.futures_account_balance()

    def get_available_usdt_balance(self) -> float:
        """
        Повертає доступний USDT-баланс на ф'ючерсах.
        В OFFLINE режимі повертає 1000.0 як фейкове значення.
        """
        balances = self.get_futures_balance_raw()
        for b in balances:
            asset = b.get("asset")
            if asset == "USDT":
                try:
                    return float(b.get("withdrawAvailable", b.get("balance", 0.0)))
                except (TypeError, ValueError):
                    return 0.0
        return 0.0
