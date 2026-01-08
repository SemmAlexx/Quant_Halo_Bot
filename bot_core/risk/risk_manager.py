from loguru import logger

from bot_core.config.settings import Settings


class RiskManager:
    """
    Простий ризик-менеджмент для USDT-ф'ючерсів.

    Ідея:
    - ризикуємо X% від балансу на угоду (max_risk_per_trade),
    - є ціна входу та стоп-лосс,
    - рахуємо кількість монети так, щоб при спрацюванні стопу
      ми втратили не більше допустимого ризику.
    """

    def __init__(self, settings: Settings):
        self.settings = settings

    def calculate_position_size(
        self,
        balance_usdt: float,
        entry_price: float,
        stop_price: float,
        leverage: int,
    ) -> dict:
        """
        Повертає:
        - quantity: кількість монети (BTC, ETH і т.д.),
        - notional: ноціонал (вартість позиції в USDT),
        - risk_usdt: сума під ризиком при спрацюванні стопу,
        - used_leverage: фактично використане плече (обрізане по максимуму з налаштувань).
        """
        if balance_usdt <= 0:
            logger.warning(
                "Balance is zero or negative, cannot calculate position size."
            )
            return {
                "quantity": 0.0,
                "notional": 0.0,
                "risk_usdt": 0.0,
                "used_leverage": 0,
            }

        max_risk_fraction = self.settings.risk.max_risk_per_trade
        max_leverage_allowed = self.settings.risk.max_leverage

        used_leverage = min(leverage, max_leverage_allowed)

        price_diff = abs(entry_price - stop_price)
        if price_diff <= 0:
            logger.warning(
                "Price diff between entry and stop is zero. Cannot calculate risk."
            )
            return {
                "quantity": 0.0,
                "notional": 0.0,
                "risk_usdt": 0.0,
                "used_leverage": used_leverage,
            }

        # Скільки USDT ми готові ризикувати
        risk_usdt = balance_usdt * max_risk_fraction

        # Для USDT-ф'ючерсів: PnL ≈ (entry - stop) * quantity
        # => quantity = risk_usdt / price_diff
        quantity = risk_usdt / price_diff

        # Вартість позиції
        notional = quantity * entry_price

        # Перевіряємо, щоб не перевищити balance * leverage
        max_notional = balance_usdt * used_leverage
        if notional > max_notional:
            logger.warning(
                f"Notional {notional:.2f} USDT > max_notional {max_notional:.2f} USDT. "
                f"Зменшуємо позицію до максимально допустимої."
            )
            notional = max_notional
            quantity = notional / entry_price

        logger.info(
            f"Calculated position size: qty={quantity:.6f}, notional={notional:.2f} USDT, "
            f"risk={risk_usdt:.2f} USDT, leverage={used_leverage}"
        )

        return {
            "quantity": float(quantity),
            "notional": float(notional),
            "risk_usdt": float(risk_usdt),
            "used_leverage": int(used_leverage),
        }
