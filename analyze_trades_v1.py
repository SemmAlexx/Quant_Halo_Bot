#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _safe_float(x: Any, default: float = 0.0) -> float:
    try:
        if x is None:
            return float(default)
        return float(x)
    except Exception:
        return float(default)


def _safe_int(x: Any, default: int | None = None) -> int | None:
    try:
        if x is None:
            return default
        return int(float(x))
    except Exception:
        return default


def _iso_to_ts_sec(iso: str | None) -> int | None:
    if not iso:
        return None
    try:
        s = str(iso).replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except Exception:
        return None


def _normalize_epoch_to_sec(ts: int | float | None) -> int | None:
    """
    Accepts seconds or milliseconds epoch.
    If value looks like ms (>1e12), convert to seconds.
    """
    if ts is None:
        return None
    try:
        v = float(ts)
        if v > 1e12:  # ms epoch
            v = v / 1000.0
        return int(v)
    except Exception:
        return None


def _pick_ts_sec(row: dict, keys: tuple[str, ...]) -> int | None:
    """
    Best-effort timestamp picking:
    - prefer numeric epoch keys (sec or ms)
    - fallback to ISO keys (opened_at / closed_at)
    """
    for k in keys:
        if k in row and row[k] is not None:
            v = row[k]
            if isinstance(v, (int, float)):
                out = _normalize_epoch_to_sec(v)
                if out is not None:
                    return out
            if isinstance(v, str) and v.strip():
                # could be numeric or iso
                out = _normalize_epoch_to_sec(_safe_int(v))
                if out is not None:
                    return out
                out = _iso_to_ts_sec(v)
                if out is not None:
                    return out
    return None


def _load_rows(path: str) -> list[dict]:
    p = Path(path)
    if not p.exists():
        return []
    rows: list[dict] = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except Exception:
            continue
    return rows


def _ev_upper(r: dict) -> str:
    return str(r.get("event") or r.get("type") or r.get("action") or "").strip().upper()


def _is_open_row(r: dict) -> bool:
    ev = _ev_upper(r)
    if ev in {"OPEN", "ENTRY", "ENTER"}:
        return True
    if r.get("is_open") is True and (r.get("exit_reason") in (None, "", "null")):
        return True
    # heuristic: has entry/opened_at but no clear close markers
    if (
        r.get("entry_price") is not None
        and r.get("exit_price") is None
        and r.get("closed_at") is None
    ):
        return True
    return False


def _is_close_row(r: dict) -> bool:
    ev = _ev_upper(r)
    if ev in {"CLOSE", "CLOSED", "EXIT"}:
        return True
    if r.get("is_open") is False:
        return True
    if r.get("exit_reason") in ("TP", "SL", "TIME"):
        return True
    if r.get("closed_at") is not None and r.get("exit_price") is not None:
        return True
    # heuristic: any realized PnL field implies a close row
    if r.get("pnl_usdt") is not None or r.get("pnl") is not None:
        return True
    return False


@dataclass
class TradeClosed:
    trade_id: str
    symbol: str
    side: str
    strategy: str
    leverage: int
    risk_frac: float | None
    notional: float | None
    pnl_usdt: float
    pnl_pct: float | None
    exit_reason: str | None
    opened_at_ts: int | None
    closed_at_ts: int | None


def extract_closed_trades(trades_path: str) -> list[TradeClosed]:
    rows = _load_rows(trades_path)

    by_id: dict[str, list[dict]] = {}
    for r in rows:
        tid = str(r.get("trade_id") or "").strip()
        if not tid:
            continue
        by_id.setdefault(tid, []).append(r)

    closed: list[TradeClosed] = []
    for tid, grp in by_id.items():
        opens = [g for g in grp if _is_open_row(g)]
        closes = [g for g in grp if _is_close_row(g)]

        if not closes:
            continue

        # Choose best open: earliest open timestamp
        open_row = None
        if opens:
            open_row = sorted(
                opens,
                key=lambda x: _pick_ts_sec(
                    x,
                    (
                        "opened_at_ts",
                        "open_ts",
                        "ts_open",
                        "ts",
                        "timestamp",
                        "opened_at",
                        "open_time",
                    ),
                )
                or 0,
            )[0]

        # Choose best close: latest close timestamp
        close_row = sorted(
            closes,
            key=lambda x: _pick_ts_sec(
                x,
                (
                    "closed_at_ts",
                    "close_ts",
                    "ts_close",
                    "exit_ts",
                    "ts",
                    "timestamp",
                    "closed_at",
                    "close_time",
                ),
            )
            or 0,
        )[-1]

        opened_at_ts = None
        if open_row is not None:
            opened_at_ts = _pick_ts_sec(
                open_row,
                (
                    "opened_at_ts",
                    "open_ts",
                    "ts_open",
                    "ts",
                    "timestamp",
                    "opened_at",
                    "open_time",
                ),
            )
        if opened_at_ts is None:
            # fallback: sometimes open ts is duplicated into close row
            opened_at_ts = _pick_ts_sec(
                close_row,
                ("opened_at_ts", "open_ts", "ts_open", "opened_at", "open_time"),
            )

        closed_at_ts = _pick_ts_sec(
            close_row,
            (
                "closed_at_ts",
                "close_ts",
                "ts_close",
                "exit_ts",
                "ts",
                "timestamp",
                "closed_at",
                "close_time",
            ),
        )

        # Require realized pnl field presence (but allow 0.0 if explicitly present)
        if "pnl_usdt" in close_row:
            pnl = _safe_float(close_row.get("pnl_usdt"), 0.0)
        elif "pnl" in close_row:
            pnl = _safe_float(close_row.get("pnl"), 0.0)
        else:
            continue

        closed.append(
            TradeClosed(
                trade_id=tid,
                symbol=str(close_row.get("symbol") or ""),
                side=str(close_row.get("side") or ""),  # usually LONG/SHORT
                strategy=str(close_row.get("strategy") or ""),
                leverage=int(_safe_int(close_row.get("leverage"), 1) or 1),
                risk_frac=(
                    None
                    if close_row.get("risk_frac") is None
                    else _safe_float(close_row.get("risk_frac"))
                ),
                notional=(
                    None
                    if close_row.get("notional") is None
                    else _safe_float(close_row.get("notional"))
                ),
                pnl_usdt=float(pnl),
                pnl_pct=(
                    None
                    if close_row.get("pnl_pct") is None
                    else _safe_float(close_row.get("pnl_pct"))
                ),
                exit_reason=(
                    None
                    if close_row.get("exit_reason") is None
                    else str(close_row.get("exit_reason"))
                ),
                opened_at_ts=opened_at_ts,
                closed_at_ts=closed_at_ts,
            )
        )

    # sort by close time
    closed.sort(key=lambda t: (t.closed_at_ts or 0, t.trade_id))
    return closed


def _max_drawdown(equity: list[float]) -> float:
    if not equity:
        return 0.0
    peak = equity[0]
    mdd = 0.0
    for x in equity:
        if x > peak:
            peak = x
        dd = peak - x
        if dd > mdd:
            mdd = dd
    return float(mdd)


def _streaks(pnls: list[float]) -> tuple[int, int]:
    best_win = 0
    best_loss = 0
    cur_w = 0
    cur_l = 0
    for p in pnls:
        if p > 0:
            cur_w += 1
            cur_l = 0
        elif p < 0:
            cur_l += 1
            cur_w = 0
        else:
            cur_w = 0
            cur_l = 0
        best_win = max(best_win, cur_w)
        best_loss = max(best_loss, cur_l)
    return best_win, best_loss


def compute_metrics(trades_path: str) -> dict[str, Any]:
    trades = extract_closed_trades(trades_path)
    n = len(trades)
    if n == 0:
        return {"trades": 0}

    pnls = [t.pnl_usdt for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]

    equity: list[float] = []
    s = 0.0
    for p in pnls:
        s += p
        equity.append(s)

    winrate = (len(wins) / n) if n else 0.0
    pnl_sum = float(sum(pnls))
    pnl_avg = float(pnl_sum / n) if n else 0.0

    gross_win = float(sum(wins)) if wins else 0.0
    gross_loss = float(sum(losses)) if losses else 0.0  # negative
    profit_factor = (gross_win / abs(gross_loss)) if gross_loss < 0 else float("inf")

    mdd = _max_drawdown(equity)
    best_win_streak, best_loss_streak = _streaks(pnls)

    # mean / std of trade pnl
    mean = pnl_avg
    var = sum((p - mean) ** 2 for p in pnls) / max(1, (n - 1))
    std = var**0.5
    sharpe_like = (mean / std) if std > 1e-12 else 0.0

    by_reason: dict[str, int] = {}
    by_strategy: dict[str, dict[str, Any]] = {}
    by_symbol: dict[str, dict[str, Any]] = {}

    def _acc(bucket: dict, key: str, pnl: float):
        d = bucket.setdefault(key, {"trades": 0, "pnl_sum": 0.0, "wins": 0})
        d["trades"] += 1
        d["pnl_sum"] += float(pnl)
        if pnl > 0:
            d["wins"] += 1

    for t in trades:
        r = str(t.exit_reason or "NA")
        by_reason[r] = by_reason.get(r, 0) + 1
        _acc(by_strategy, t.strategy or "NA", t.pnl_usdt)
        _acc(by_symbol, t.symbol or "NA", t.pnl_usdt)

    for b in (by_strategy, by_symbol):
        for k, d in b.items():
            d["winrate"] = (d["wins"] / d["trades"]) if d["trades"] else 0.0

    t0 = trades[0].closed_at_ts or 0
    t1 = trades[-1].closed_at_ts or 0

    return {
        "trades": n,
        "winrate": winrate,
        "pnl_sum": pnl_sum,
        "pnl_avg": pnl_avg,
        "profit_factor": profit_factor,
        "max_drawdown_usdt": mdd,
        "best_win_streak": best_win_streak,
        "best_loss_streak": best_loss_streak,
        "sharpe_like": sharpe_like,
        "gross_win": gross_win,
        "gross_loss": gross_loss,
        "reasons": by_reason,
        "by_strategy": by_strategy,
        "by_symbol": by_symbol,
        "start_close_ts": t0,
        "end_close_ts": t1,
    }


def _top(
    bucket: dict[str, dict[str, Any]], n: int = 5, key: str = "pnl_sum"
) -> list[tuple[str, dict[str, Any]]]:
    items = list(bucket.items())
    items.sort(key=lambda kv: float(kv[1].get(key, 0.0)), reverse=True)
    return items[:n]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("trades_file", type=str, help="path to trades.jsonl")
    ap.add_argument("--top", type=int, default=5)
    args = ap.parse_args()

    m = compute_metrics(args.trades_file)
    if m.get("trades", 0) == 0:
        print("No closed trades found.")
        return

    print("=== TRADES REPORT ===")
    print(f"file: {args.trades_file}")
    print(f"trades: {m['trades']}")
    print(f"winrate: {m['winrate']:.2%}")
    print(f"pnl_sum: {m['pnl_sum']:.2f} USDT | pnl_avg: {m['pnl_avg']:.4f}")
    pf = m["profit_factor"]
    print(f"profit_factor: {pf if pf != float('inf') else 'inf'}")
    print(f"max_drawdown: {m['max_drawdown_usdt']:.2f} USDT")
    print(f"streaks: win={m['best_win_streak']} loss={m['best_loss_streak']}")
    print(f"sharpe_like: {m['sharpe_like']:.3f}")
    print("reasons:", m["reasons"])

    print("\n--- TOP strategies by pnl_sum ---")
    for name, d in _top(m["by_strategy"], n=args.top, key="pnl_sum"):
        print(
            f"{name:28s} trades={d['trades']:4d} winrate={d['winrate']:.2%} pnl_sum={d['pnl_sum']:.2f}"
        )

    print("\n--- TOP symbols by pnl_sum ---")
    for name, d in _top(m["by_symbol"], n=args.top, key="pnl_sum"):
        print(
            f"{name:10s} trades={d['trades']:4d} winrate={d['winrate']:.2%} pnl_sum={d['pnl_sum']:.2f}"
        )


if __name__ == "__main__":
    main()
