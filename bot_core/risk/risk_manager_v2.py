from __future__ import annotations

from dataclasses import dataclass

from loguru import logger


@dataclass
class PositionSizeResult:
    quantity: float
    notional: float
    risk_usdt: float
    risk_frac: float  # <-- NEW


class RiskManagerV2:
    """
    RiskManager with per-trade override.
    qty is sized so that SL hit ~= risk_usdt.
    """

    def __init__(self, settings):
        self.settings = settings

    def calculate_position_size(
        self,
        balance_usdt: float,
        entry_price: float,
        stop_price: float,
        leverage: int,
        risk_fraction_override: float | None = None,
    ) -> PositionSizeResult:
        risk_fraction = (
            float(risk_fraction_override)
            if risk_fraction_override is not None
            else float(getattr(self.settings.risk, "risk_per_trade", 0.01))
        )

        risk_usdt = balance_usdt * risk_fraction
        stop_dist = abs(entry_price - stop_price)
        if stop_dist <= 0:
            return PositionSizeResult(
                quantity=0.0,
                notional=0.0,
                risk_usdt=0.0,
                risk_frac=float(risk_fraction),
            )

        qty = risk_usdt / stop_dist
        notional = qty * entry_price

        logger.info(
            f"[RMv2] qty={qty:.6f} notional={notional:.2f} risk={risk_usdt:.2f} "
            f"risk_frac={risk_fraction:.4f} lev={leverage}"
        )
        return PositionSizeResult(
            quantity=float(qty),
            notional=float(notional),
            risk_usdt=float(risk_usdt),
            risk_frac=float(risk_fraction),
        )
