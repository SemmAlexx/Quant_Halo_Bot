import json
from pathlib import Path
from typing import Any, Mapping

from loguru import logger

from bot_core.data.trade_models import Trade


class TradeStore:
    """
    Дуже проста "памʼять": пишемо кожну угоду одним JSON рядком (jsonl).
    Підтримує як:
    - Pydantic-модель Trade (trade_models.py)
    - dict / mapping (наприклад TradeV3.__dict__)
    """

    def __init__(self, filepath: str = "trades.jsonl"):
        self.path = Path(filepath)

    def _to_dict(self, trade: Any) -> dict:
        # Pydantic v2
        if hasattr(trade, "model_dump"):
            return dict(trade.model_dump())

        # Dataclass або обʼєкт з __dict__
        if hasattr(trade, "__dict__") and isinstance(trade.__dict__, dict):
            return dict(trade.__dict__)

        # dict-like
        if isinstance(trade, Mapping):
            return dict(trade)

        raise TypeError(f"TradeStore.append: unsupported trade type: {type(trade)}")

    def append(self, trade: Trade | dict) -> None:
        line = self._to_dict(trade)

        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")

        trade_id = line.get("trade_id", "?")
        symbol = line.get("symbol", "?")
        side = line.get("side", "?")
        logger.info(f"Trade stored: {trade_id} ({symbol} {side})")
