from pydantic import BaseModel
from datetime import datetime
from typing import Literal, Optional


Side = Literal["LONG", "SHORT"]
ExitReason = Literal["TP", "SL", "MANUAL", "TIMEOUT", "SIGNAL"]


class Trade(BaseModel):
    trade_id: str
    symbol: str
    side: Side
    strategy: str

    entry_price: float
    stop_price: float
    take_price: float
    quantity: float
    leverage: int

    opened_at: str
    closed_at: Optional[str] = None

    exit_price: Optional[float] = None
    pnl_usdt: Optional[float] = None
    pnl_pct: Optional[float] = None
    exit_reason: Optional[ExitReason] = None

    notes: Optional[str] = None

    @staticmethod
    def now_iso() -> str:
        return datetime.utcnow().isoformat()
