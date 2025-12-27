from pydantic import BaseModel
import os


class BinanceSettings(BaseModel):
    api_key: str
    api_secret: str
    use_testnet: bool = True  # стартуємо з TESTNET


class TelegramSettings(BaseModel):
    bot_token: str | None = None
    chat_id: str | None = None  # потім додамо твій чат/канал


class RiskSettings(BaseModel):
    max_risk_per_trade: float = 0.01  # 1% від депо
    max_daily_drawdown: float = 0.05  # 5% просадка на день
    max_leverage: int = 5             # адекватне плече для старту


class Settings(BaseModel):
    binance: BinanceSettings
    telegram: TelegramSettings
    risk: RiskSettings


def load_settings() -> Settings:
    """
    Завантажує налаштування із змінних середовища.
    Ключі НЕ зберігаємо в коді.
    """
    binance = BinanceSettings(
        api_key=os.getenv("BINANCE_API_KEY", ""),
        api_secret=os.getenv("BINANCE_API_SECRET", ""),
        use_testnet=os.getenv("BINANCE_USE_TESTNET", "true").lower() == "true",
    )

    telegram = TelegramSettings(
        bot_token=os.getenv("TG_BOT_TOKEN"),
        chat_id=os.getenv("TG_CHAT_ID"),
    )

    risk = RiskSettings(
        max_risk_per_trade=float(os.getenv("RISK_PER_TRADE", 0.01)),
        max_daily_drawdown=float(os.getenv("MAX_DAILY_DRAWDOWN", 0.05)),
        max_leverage=int(os.getenv("MAX_LEVERAGE", 5)),
    )

    return Settings(
        binance=binance,
        telegram=telegram,
        risk=risk,
    )
