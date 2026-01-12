import re
import time
from typing import Any, Dict, Optional

from bot_core.learning.experience_store_v1 import ExperienceRecord, ExperienceStoreV1


def _extract_float(pattern: str, text: str) -> Optional[float]:
    m = re.search(pattern, text or "")
    if not m:
        return None
    try:
        return float(m.group(1))
    except Exception:
        return None


def _extract_from_notes(notes: str) -> Dict[str, Any]:
    """
    We parse what we can from notes/scanner_reason (v1).
    Later we will store structured features earlier in pipeline (v2).
    """
    out: Dict[str, Any] = {}

    # Common patterns we already log in scanner/strategy
    out["ema_diff_pct"] = _extract_float(r"EMA20-EMA50=([\-0-9\.]+)%", notes)
    out["rsi"] = _extract_float(r"RSI=([0-9\.]+)", notes)
    out["atr_pct"] = _extract_float(r"ATR%=([0-9\.]+)", notes)
    out["vol_ratio"] = _extract_float(r"VolRatio=([0-9\.]+)", notes)
    out["score"] = _extract_float(r"Score=([0-9\.]+)", notes)
    return out


class PostTradeAnalyzerV1:
    def __init__(self, store: ExperienceStoreV1):
        self.store = store

    def record_closed_trade(
        self,
        trade: Any,
        exit_price: float,
        reason: str,
        analysis: str,
        scanner_reason: str = "",
    ) -> Dict[str, Any]:
        # trade fields expected from your TradeEngine/Trade object:
        # id, symbol, side, strategy, entry_price, stop_price, take_price, qty, leverage, pnl_usdt, pnl_pct, notes
        notes = getattr(trade, "notes", "") or ""
        combined_notes = notes + ("\n" + scanner_reason if scanner_reason else "")

        features = _extract_from_notes(combined_notes)
        rec = ExperienceRecord(
            ts=time.time(),
            trade_id=str(getattr(trade, "trade_id", getattr(trade, "id", "unknown"))),
            symbol=str(getattr(trade, "symbol", "")),
            side=str(getattr(trade, "side", "")),
            strategy=str(getattr(trade, "strategy", "")),
            leverage=int(getattr(trade, "leverage", 1)),
            entry=float(getattr(trade, "entry_price", 0.0)),
            stop=float(getattr(trade, "stop_price", 0.0)),
            take=float(getattr(trade, "take_price", 0.0)),
            qty=float(getattr(trade, "qty", 0.0)),
            exit=float(exit_price),
            reason=str(reason),
            pnl_usdt=float(getattr(trade, "pnl_usdt", 0.0)),
            pnl_pct=float(getattr(trade, "pnl_pct", 0.0)),
            notes=str(notes),
            scanner_reason=str(scanner_reason),
            features=features | {"post_analysis": analysis},
        )

        self.store.append(rec)
        summary = self.store.update_summary_with_trade(
            rec.strategy, rec.symbol, rec.pnl_usdt
        )
        return summary
