from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _env_str(name: str, default: str = "") -> str:
    v = os.getenv(name, "")
    v = (v or "").strip()
    return v if v else default


def _safe_float(x: Any, default: float = 0.0) -> float:
    try:
        if x is None:
            return default
        return float(x)
    except Exception:
        return default


def _safe_int(x: Any, default: int = 0) -> int:
    try:
        if x is None:
            return default
        return int(x)
    except Exception:
        return default


def _safe_str(x: Any, default: str = "") -> str:
    try:
        if x is None:
            return default
        return str(x)
    except Exception:
        return default


def _is_close_trade_dict(trade: dict) -> bool:
    """
    Conservative CLOSE detector.
    We only want to update experience on CLOSE to avoid doubling stats.
    """
    if not isinstance(trade, dict):
        return False

    ev = _safe_str(trade.get("event") or trade.get("type") or "").strip().upper()
    if ev in {"CLOSE", "CLOSED", "EXIT", "CLOSE_TRADE"}:
        return True

    is_open = trade.get("is_open", None)
    if is_open is False:
        return True
    if is_open is True:
        return False

    if trade.get("closed_at") is not None:
        return True
    if trade.get("exit_price") is not None or trade.get("exit") is not None:
        return True

    reason = (
        _safe_str(trade.get("exit_reason") or trade.get("reason") or "").strip().upper()
    )
    if reason in {"TP", "SL", "TIME"}:
        return True

    return False


@dataclass(init=False)
class ExperienceRecord:
    """
    Flexible record compatible with PostTradeAnalyzerV1 / engines that may pass evolving kwargs.
    """

    ts: float
    trade_id: str
    symbol: str
    side: str
    tf: str

    strategy: str
    pnl_usdt: float
    pnl_pct: float
    exit_reason: str

    entry_price: float
    exit_price: float
    leverage: int
    risk_frac: float

    opened_at: str
    closed_at: str
    opened_at_ts: int
    closed_at_ts: int

    features: Optional[Dict[str, Any]]
    extra: Dict[str, Any]

    def __init__(self, **kwargs: Any):
        self.ts = float(kwargs.pop("ts", 0.0) or 0.0)
        self.trade_id = str(kwargs.pop("trade_id", "") or "")
        self.symbol = str(kwargs.pop("symbol", "") or "")
        self.side = str(kwargs.pop("side", "") or "")
        self.tf = str(kwargs.pop("tf", "") or "")

        self.strategy = str(kwargs.pop("strategy", "?") or "?").strip() or "?"
        self.pnl_usdt = float(kwargs.pop("pnl_usdt", 0.0) or 0.0)
        self.pnl_pct = float(kwargs.pop("pnl_pct", 0.0) or 0.0)

        _exit_reason = kwargs.pop("exit_reason", None)
        if _exit_reason is None or str(_exit_reason).strip() == "":
            _exit_reason = kwargs.pop("reason", None)
        if _exit_reason is None or str(_exit_reason).strip() == "":
            _exit_reason = kwargs.pop("exit", None)
        self.exit_reason = str(_exit_reason or "")

        self.entry_price = float(kwargs.pop("entry_price", 0.0) or 0.0)
        self.exit_price = float(kwargs.pop("exit_price", 0.0) or 0.0)
        self.leverage = int(kwargs.pop("leverage", 1) or 1)
        self.risk_frac = float(kwargs.pop("risk_frac", 0.0) or 0.0)

        self.opened_at = str(kwargs.pop("opened_at", "") or "")
        self.closed_at = str(kwargs.pop("closed_at", "") or "")
        self.opened_at_ts = int(kwargs.pop("opened_at_ts", 0) or 0)
        self.closed_at_ts = int(kwargs.pop("closed_at_ts", 0) or 0)

        self.features = kwargs.pop("features", None)
        if self.features is not None and not isinstance(self.features, dict):
            self.features = {"_raw": self.features}

        self.extra = dict(kwargs)

    def to_dict(self) -> Dict[str, Any]:
        d = {
            "ts": self.ts,
            "trade_id": self.trade_id,
            "symbol": self.symbol,
            "side": self.side,
            "tf": self.tf,
            "strategy": self.strategy,
            "pnl_usdt": self.pnl_usdt,
            "pnl_pct": self.pnl_pct,
            "exit_reason": self.exit_reason,
            "entry_price": self.entry_price,
            "exit_price": self.exit_price,
            "leverage": self.leverage,
            "risk_frac": self.risk_frac,
            "opened_at": self.opened_at,
            "closed_at": self.closed_at,
            "opened_at_ts": self.opened_at_ts,
            "closed_at_ts": self.closed_at_ts,
            "features": self.features,
        }
        if self.extra:
            d["extra"] = self.extra
        return d


class ExperienceStoreV1:
    """
    Rolling experience storage.

    Files:
      - <dir>/experience.jsonl          (append-only)
      - <dir>/experience_summary.json   (rolling summary)

    ENV override:
      - EXPERIENCE_DIR (or QHB_EXPERIENCE_DIR) overrides data_dir.
    """

    def __init__(
        self, data_dir: str = "data", recent_window: int = 100, seen_limit: int = 20000
    ):
        env_dir = _env_str("EXPERIENCE_DIR") or _env_str("QHB_EXPERIENCE_DIR")
        base_dir = env_dir if env_dir else data_dir

        self.data_dir = Path(base_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)

        self.summary_path = self.data_dir / "experience_summary.json"
        self.experience_path = self.data_dir / "experience.jsonl"

        self.recent_window = int(recent_window)
        self.seen_limit = int(seen_limit)

    def _default_summary(self) -> Dict[str, Any]:
        return {
            "version": 2,
            "updated_at": _now_iso(),
            "recent_window": self.recent_window,
            "by_strategy": {},
            "recent_strategies": [],
            "dominance": {},
            "seen_trade_ids": [],
        }

    def load_summary(self) -> Dict[str, Any]:
        if not self.summary_path.exists():
            return self._default_summary()

        try:
            with open(self.summary_path, "r", encoding="utf-8") as f:
                s = json.load(f)
        except Exception:
            return self._default_summary()

        if not isinstance(s, dict):
            return self._default_summary()

        s.setdefault("version", 2)
        s.setdefault("updated_at", _now_iso())
        s.setdefault("recent_window", self.recent_window)
        s.setdefault("by_strategy", {})
        s.setdefault("recent_strategies", [])
        s.setdefault("dominance", {})
        s.setdefault("seen_trade_ids", [])

        s["recent_window"] = _safe_int(s.get("recent_window"), self.recent_window)

        if not isinstance(s.get("by_strategy"), dict):
            s["by_strategy"] = {}
        if not isinstance(s.get("recent_strategies"), list):
            s["recent_strategies"] = []
        if not isinstance(s.get("dominance"), dict):
            s["dominance"] = {}
        if not isinstance(s.get("seen_trade_ids"), list):
            s["seen_trade_ids"] = []

        if len(s["seen_trade_ids"]) > max(1000, self.seen_limit):
            s["seen_trade_ids"] = s["seen_trade_ids"][-self.seen_limit :]

        return s

    def _atomic_write_json(self, path: Path, payload: Dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(
            prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, ensure_ascii=False)
            os.replace(tmp, str(path))
        finally:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except Exception:
                pass

    def _append_jsonl_atomic(self, path: Path, obj: Dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(obj, ensure_ascii=False) + "\n"
        fd, tmp = tempfile.mkstemp(
            prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(line)
            with open(tmp, "rb") as src, open(path, "ab") as dst:
                dst.write(src.read())
        finally:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except Exception:
                pass

    def save_summary(self, summary: Dict[str, Any]) -> None:
        summary = dict(summary or {})
        summary["updated_at"] = _now_iso()
        self._atomic_write_json(self.summary_path, summary)

    def _update_dominance(self, summary: Dict[str, Any]) -> None:
        recent = summary.get("recent_strategies", [])
        if not isinstance(recent, list):
            recent = []
        n = int(summary.get("recent_window") or self.recent_window or 100)
        n = max(10, n)

        recent = recent[-n:]
        counts: Dict[str, int] = {}
        for k in recent:
            k = _safe_str(k).strip() or "?"
            counts[k] = counts.get(k, 0) + 1

        total = max(1, len(recent))
        summary["dominance"] = {k: (v / total) for k, v in counts.items()}

    # ----------------------------
    # API EXPECTED BY PostTradeAnalyzerV1
    # ----------------------------

    def append(self, rec: ExperienceRecord) -> None:
        """
        PostTradeAnalyzerV1 calls:
          self.store.append(rec)
        IMPORTANT: append must NOT update summary (otherwise analyzer doubles stats),
        because analyzer also calls update_summary_with_trade().
        """
        if rec is None:
            return
        if isinstance(rec, dict):
            payload = rec
        else:
            payload = rec.to_dict()
        self._append_jsonl_atomic(self.experience_path, payload)

    def update_summary_with_trade(
        self, strategy: str, symbol: str, pnl_usdt: float, *args: Any, **kwargs: Any
    ) -> Dict[str, Any]:
        """
        PostTradeAnalyzerV1 calls:
          update_summary_with_trade(rec.strategy, rec.symbol, rec.pnl_usdt)

        We keep *args/**kwargs for forward-compat (e.g. trade_id/exit_reason).
        """
        strategy_key = _safe_str(strategy).strip() or "?"
        pnl = _safe_float(pnl_usdt, 0.0)

        trade_id = _safe_str(kwargs.get("trade_id") or "").strip()

        summary = self.load_summary()

        seen = summary.get("seen_trade_ids", [])
        if not isinstance(seen, list):
            seen = []
            summary["seen_trade_ids"] = seen

        # Optional dedupe if trade_id provided
        if trade_id:
            if trade_id in seen:
                return summary
            seen.append(trade_id)
            if len(seen) > max(1000, self.seen_limit):
                summary["seen_trade_ids"] = seen[-self.seen_limit :]

        by = summary.get("by_strategy", {})
        if not isinstance(by, dict):
            by = {}
            summary["by_strategy"] = by

        st = by.get(strategy_key)
        if not isinstance(st, dict):
            st = {
                "trades": 0,
                "wins": 0,
                "losses": 0,
                "time": 0,
                "winrate": 0.0,
                "pnl_sum": 0.0,
                "pnl_avg": 0.0,
            }
            by[strategy_key] = st

        st["trades"] = _safe_int(st.get("trades"), 0) + 1
        if pnl >= 0:
            st["wins"] = _safe_int(st.get("wins"), 0) + 1
        else:
            st["losses"] = _safe_int(st.get("losses"), 0) + 1

        st["pnl_sum"] = float(_safe_float(st.get("pnl_sum"), 0.0) + pnl)
        st["pnl_avg"] = float(st["pnl_sum"] / max(1, int(st["trades"])))
        st["winrate"] = float(_safe_int(st.get("wins"), 0) / max(1, int(st["trades"])))

        recent = summary.get("recent_strategies", [])
        if not isinstance(recent, list):
            recent = []
            summary["recent_strategies"] = recent
        recent.append(strategy_key)

        n = int(summary.get("recent_window") or self.recent_window or 100)
        n = max(10, n)
        if len(recent) > n:
            summary["recent_strategies"] = recent[-n:]

        self._update_dominance(summary)
        self.save_summary(summary)
        return summary

    # ----------------------------
    # Optional helper (trade dict ingestion)
    # ----------------------------

    def ingest_trade(self, trade: Dict[str, Any]) -> bool:
        """
        If some code wants to pass raw trade dict (CLOSE only),
        we can ingest it here (append + update summary once).
        """
        if not isinstance(trade, dict):
            return False
        if not _is_close_trade_dict(trade):
            return False

        rec = ExperienceRecord(
            ts=float(trade.get("ts") or 0.0) or 0.0,
            trade_id=_safe_str(trade.get("trade_id") or trade.get("id") or "").strip(),
            symbol=_safe_str(trade.get("symbol")),
            side=_safe_str(trade.get("side")),
            tf=_safe_str(trade.get("tf")),
            strategy=_safe_str(trade.get("strategy") or "?"),
            pnl_usdt=_safe_float(trade.get("pnl_usdt")),
            pnl_pct=_safe_float(trade.get("pnl_pct")),
            exit_reason=_safe_str(
                trade.get("exit_reason") or trade.get("reason") or trade.get("exit")
            ),
            entry_price=_safe_float(trade.get("entry_price")),
            exit_price=_safe_float(trade.get("exit_price")),
            leverage=_safe_int(trade.get("leverage"), 1),
            risk_frac=_safe_float(trade.get("risk_frac")),
            opened_at=_safe_str(trade.get("opened_at")),
            closed_at=_safe_str(trade.get("closed_at")),
            opened_at_ts=_safe_int(trade.get("opened_at_ts"), 0),
            closed_at_ts=_safe_int(trade.get("closed_at_ts"), 0),
            features=trade.get("features", None),
            **{"_raw_trade": trade},
        )

        self.append(rec)
        self.update_summary_with_trade(
            rec.strategy, rec.symbol, rec.pnl_usdt, trade_id=rec.trade_id
        )
        return True
