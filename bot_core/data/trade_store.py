import json
from pathlib import Path
from loguru import logger
from bot_core.data.trade_models import Trade


class TradeStore:
    """
    Дуже проста "памʼять": пишемо кожну угоду одним JSON рядком (jsonl).
    Це:
    - легко читати
    - легко аналізувати
    - потім можна перенести в SQLite/Postgres без болю
    """

    def __init__(self, filepath: str = "trades.jsonl"):
        self.path = Path(filepath)

    def append(self, trade: Trade) -> None:
        line = trade.model_dump()
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")
        logger.info(f"Trade stored: {trade.trade_id} ({trade.symbol} {trade.side})")
