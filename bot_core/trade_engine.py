import uuid
from typing import Any

from loguru import logger

from bot_core.data.trade_models import Trade
from bot_core.data.trade_store import TradeStore
from bot_core.exchange.binance_client_v4 import BinanceClientWrapperV4
from bot_core.notifiers.telegram_notifier import TelegramNotifier
from bot_core.risk.risk_manager import RiskManager


class TradeEngine:
    def __init__(
        self,
        client: BinanceClientWrapperV4,
        risk: RiskManager,
        store: TradeStore,
        notifier: TelegramNotifier,
    ):
        self.client = client
        self.risk = risk
        self.store = store
        self.notifier = notifier

    def _fmt_open(self, t: Trade) -> str:
        return (
            f"🟢 OPEN\n"
            f"📌 {t.symbol} | {t.side}\n"
            f"🧠 Strategy: {t.strategy}\n"
            f"🎯 Entry: {t.entry_price}\n"
            f"🛑 Stop: {t.stop_price}\n"
            f"🏁 Take: {t.take_price}\n"
            f"⚙️ Lev: {t.leverage}\n"
            f"📦 Qty: {t.quantity:.6f}\n"
            f"📝 {t.notes or ''}\n"
            f"🆔 {t.trade_id}"
        )

    def _fmt_close(self, t: Trade) -> str:
        sign = "✅" if (t.pnl_usdt or 0) >= 0 else "❌"
        return (
            f"{sign} CLOSE\n"
            f"📌 {t.symbol} | {t.side}\n"
            f"🧠 Strategy: {t.strategy}\n"
            f"💰 Exit: {t.exit_price} ({t.exit_reason})\n"
            f"📈 PnL: {t.pnl_usdt:.2f} USDT ({t.pnl_pct:.2f}%)\n"
            f"📝 {t.notes or ''}\n"
            f"🆔 {t.trade_id}"
        )

    def open_trade(
        self,
        symbol: str,
        side: str,  # "LONG" | "SHORT"
        strategy: str,
        balance_usdt: float,
        entry_price: float,
        stop_price: float,
        take_price: float,
        leverage: int,
        notes: str = "",
    ) -> Trade:
        pos: dict[str, Any] = self.risk.calculate_position_size(
            balance_usdt=balance_usdt,
            entry_price=entry_price,
            stop_price=stop_price,
            leverage=leverage,
        )

        trade = Trade(
            trade_id=str(uuid.uuid4())[:8],
            symbol=symbol,
            side=side,
            strategy=strategy,
            entry_price=entry_price,
            stop_price=stop_price,
            take_price=take_price,
            quantity=pos["quantity"],
            leverage=pos["used_leverage"],
            opened_at=Trade.now_iso(),
            notes=notes or None,
        )

        logger.info(
            f"[OPEN] {trade.strategy} | {trade.symbol} {trade.side} | "
            f"entry={trade.entry_price} stop={trade.stop_price} take={trade.take_price} "
            f"qty={trade.quantity:.6f} lev={trade.leverage}"
        )

        # OFFLINE: реально не відправляємо ордер. ONLINE: реалізуємо пізніше
        if getattr(self.client, "available", False):
            logger.warning(
                "ONLINE mode: ордери поки НЕ реалізовані (зробимо наступним кроком)."
            )

        self.store.append(trade)
        self.notifier.send(self._fmt_open(trade))
        return trade

    def close_trade(
        self, trade: Trade, exit_price: float, reason: str, analysis: str = ""
    ) -> Trade:
        trade.closed_at = Trade.now_iso()
        trade.exit_price = exit_price
        trade.exit_reason = reason

        if analysis:
            trade.notes = (
                trade.notes + "\n" if trade.notes else ""
            ) + f"Post-analysis: {analysis}"

        # PnL (спрощено)
        if trade.side == "LONG":
            pnl = (exit_price - trade.entry_price) * trade.quantity
        else:
            pnl = (trade.entry_price - exit_price) * trade.quantity

        trade.pnl_usdt = float(pnl)
        trade.pnl_pct = (
            float((pnl / (trade.entry_price * trade.quantity)) * 100)
            if trade.quantity > 0
            else 0.0
        )

        logger.info(
            f"[CLOSE] {trade.strategy} | {trade.symbol} {trade.side} | "
            f"exit={trade.exit_price} reason={trade.exit_reason} "
            f"PnL={trade.pnl_usdt:.2f} USDT ({trade.pnl_pct:.2f}%)"
        )

        self.store.append(trade)
        self.notifier.send(self._fmt_close(trade))
        return trade
