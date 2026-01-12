from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping

from loguru import logger


@dataclass
class TradeV3:
    trade_id: str
    symbol: str
    side: str
    strategy: str

    entry_price: float
    stop_price: float
    take_price: float

    risk_frac: float | None
    risk_usdt: float | None
    notional: float | None

    quantity: float
    leverage: int

    opened_at: str
    opened_at_ts: int | None = None

    closed_at: str | None = None
    closed_at_ts: int | None = None

    exit_price: float | None = None
    pnl_usdt: float | None = None
    pnl_pct: float | None = None
    exit_reason: str | None = None
    notes: str | None = None

    # event-based journal fields
    event: str | None = None  # "OPEN" / "CLOSE"
    is_open: bool | None = None


class TradeEngineV3:
    def __init__(self, client, risk_manager, store, notifier):
        self.client = client
        self.risk = risk_manager
        self.store = store
        self.notifier = notifier

    def _get_sizing_field(self, sizing: Any, key: str, default: Any = None) -> Any:
        if isinstance(sizing, Mapping):
            return sizing.get(key, default)
        return getattr(sizing, key, default)

    def _utcnow_iso(self) -> str:
        return datetime.now(timezone.utc).isoformat()

    def open_trade(
        self,
        symbol: str,
        side: str,
        strategy: str,
        balance_usdt: float,
        entry_price: float,
        stop_price: float,
        take_price: float,
        leverage: int,
        notes: str | None = None,
        risk_fraction_override: float | None = None,
        opened_at: str | None = None,
        opened_at_ts: int | None = None,
    ) -> TradeV3:
        import secrets

        # call risk manager (supports override in RMv2)
        try:
            sizing = self.risk.calculate_position_size(
                balance_usdt=float(balance_usdt),
                entry_price=float(entry_price),
                stop_price=float(stop_price),
                leverage=int(leverage),
                risk_fraction_override=risk_fraction_override,
            )
        except TypeError:
            sizing = self.risk.calculate_position_size(
                balance_usdt=float(balance_usdt),
                entry_price=float(entry_price),
                stop_price=float(stop_price),
                leverage=int(leverage),
            )

        qty = float(self._get_sizing_field(sizing, "quantity", 0.0))
        notional = self._get_sizing_field(sizing, "notional", None)
        risk_usdt = self._get_sizing_field(sizing, "risk_usdt", None)
        risk_frac = self._get_sizing_field(sizing, "risk_frac", None)

        # fallback compute, if needed
        if risk_frac is None and risk_usdt is not None and float(balance_usdt) > 0:
            try:
                risk_frac = float(risk_usdt) / float(balance_usdt)
            except Exception:
                risk_frac = None

        trade = TradeV3(
            trade_id=secrets.token_hex(4),
            symbol=symbol,
            side=side,
            strategy=strategy,
            entry_price=float(entry_price),
            stop_price=float(stop_price),
            take_price=float(take_price),
            risk_frac=float(risk_frac) if risk_frac is not None else None,
            risk_usdt=float(risk_usdt) if risk_usdt is not None else None,
            notional=float(notional) if notional is not None else None,
            quantity=qty,
            leverage=int(leverage),
            opened_at=str(opened_at) if opened_at is not None else self._utcnow_iso(),
            opened_at_ts=int(opened_at_ts) if opened_at_ts is not None else None,
            notes=notes,
            event="OPEN",
            is_open=True,
        )

        logger.info(
            f"[OPEN v3] {strategy} | {symbol} {side} entry={trade.entry_price} stop={trade.stop_price} "
            f"take={trade.take_price} qty={trade.quantity:.6f} lev={trade.leverage} "
            f"risk_frac={trade.risk_frac} risk_usdt={trade.risk_usdt} notional={trade.notional}"
        )

        # event-based: store OPEN row
        self.store.append(trade.__dict__)
        return trade

    def close_trade(
        self,
        trade: TradeV3,
        exit_price: float,
        reason: str,
        analysis: str,
        closed_at: str | None = None,
        closed_at_ts: int | None = None,
    ):
        trade.exit_price = float(exit_price)
        trade.exit_reason = str(reason)

        # allow offline to pass deterministic timestamps
        trade.closed_at = (
            str(closed_at) if closed_at is not None else self._utcnow_iso()
        )
        trade.closed_at_ts = (
            int(closed_at_ts) if closed_at_ts is not None else trade.closed_at_ts
        )

        if trade.side == "LONG":
            pnl = (trade.exit_price - trade.entry_price) * trade.quantity
        else:
            pnl = (trade.entry_price - trade.exit_price) * trade.quantity

        trade.pnl_usdt = float(pnl)
        notional = (
            (trade.entry_price * trade.quantity)
            if trade.entry_price and trade.quantity
            else 0.0
        )
        trade.pnl_pct = (trade.pnl_usdt / notional) * 100.0 if notional > 0 else 0.0

        if trade.notes:
            trade.notes = trade.notes + "\n" + f"Post-analysis: {analysis}"
        else:
            trade.notes = f"Post-analysis: {analysis}"

        trade.event = "CLOSE"
        trade.is_open = False

        logger.info(
            f"[CLOSE v3] {trade.strategy} | {trade.symbol} {trade.side} exit={trade.exit_price} "
            f"reason={reason} PnL={trade.pnl_usdt:.2f}USDT ({trade.pnl_pct:.2f}%) "
            f"risk_frac={trade.risk_frac} risk_usdt={trade.risk_usdt} notional={trade.notional}"
        )

        # event-based: store CLOSE row
        self.store.append(trade.__dict__)
