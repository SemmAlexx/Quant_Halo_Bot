from __future__ import annotations

import json
from pathlib import Path

from loguru import logger


class TradeStoreV2:
    """
    Compatible store:
    - accepts dict
    - accepts pydantic models (model_dump)
    - accepts dataclasses / objects with __dict__
    """

    def __init__(self, path: str):
        self.path = Path(path)

    def append(self, trade):
        if trade is None:
            return

        # normalize to dict
        if isinstance(trade, dict):
            data = trade
        elif hasattr(trade, "model_dump"):
            data = trade.model_dump()
        elif hasattr(trade, "__dict__"):
            data = dict(trade.__dict__)
        else:
            raise TypeError(
                f"TradeStoreV2.append: unsupported trade type: {type(trade)}"
            )

        self.path.parent.mkdir(parents=True, exist_ok=True)

        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(data, ensure_ascii=False) + "\n")

        logger.info(
            f"[TradeStoreV2] stored trade_id={data.get('trade_id')} symbol={data.get('symbol')}"
        )
