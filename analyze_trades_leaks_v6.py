#!/usr/bin/env python3
"""
Trades JSONL Leak Analyzer v6 (robust)

Goal:
- Work with slightly different JSONL schemas (side/type/event/action).
- Group rows by trade_id, detect OPEN/CLOSE rows, compute durations.
- Flag same-timestamp closes (<= 1s) and exact TP/SL hits.

Usage:
  python analyze_trades_leaks_v6.py --file trades.jsonl --top 50
Optional:
  --same-sec 1
  --fast-sec 60
  --eps 1e-9
"""
from __future__ import annotations

import argparse
import json
import math
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple


def parse_iso(s: str) -> Optional[datetime]:
    try:
        # allow "...Z"
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def parse_ts(x: Any) -> Optional[float]:
    """Return epoch seconds as float if possible."""
    if x is None:
        return None
    if isinstance(x, (int, float)):
        # sometimes ms
        v = float(x)
        if v > 1e12:
            v /= 1000.0
        return v
    if isinstance(x, str):
        dt = parse_iso(x)
        if dt:
            return dt.timestamp()
        # numeric as string
        try:
            v = float(x)
            if v > 1e12:
                v /= 1000.0
            return v
        except Exception:
            return None
    return None


def seconds_between(a: Optional[float], b: Optional[float]) -> Optional[float]:
    if a is None or b is None:
        return None
    return float(b) - float(a)


def f_eq(a: Any, b: Any, eps: float) -> bool:
    try:
        fa = float(a); fb = float(b)
        if not (math.isfinite(fa) and math.isfinite(fb)):
            return False
        return abs(fa - fb) <= eps
    except Exception:
        return False


def get_trade_id(row: Dict[str, Any]) -> Optional[str]:
    for k in ("trade_id", "id", "tid", "uuid"):
        if k in row and row[k] is not None:
            return str(row[k])
    return None


def get_event(row: Dict[str, Any]) -> str:
    # normalize typical keys
    for k in ("event", "type", "side", "action", "kind", "status"):
        v = row.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip().upper()
    return ""


def is_open_row(row: Dict[str, Any]) -> bool:
    ev = get_event(row)
    if any(x in ev for x in ("OPEN", "ENTRY", "ENTER")):
        return True
    # heuristic: has entry_price/opened_at but no exit_price/closed_at
    if row.get("entry_price") is not None and row.get("exit_price") is None and row.get("closed_at") is None:
        return True
    return False


def is_close_row(row: Dict[str, Any]) -> bool:
    ev = get_event(row)
    if any(x in ev for x in ("CLOSE", "EXIT")):
        return True
    # heuristic: has exit_price/closed_at/reason
    if row.get("exit_price") is not None or row.get("closed_at") is not None or row.get("exit_reason") is not None:
        # but avoid misclassifying opens that already include exit placeholders
        return True
    return False


def pick_open_ts(row: Dict[str, Any]) -> Optional[float]:
    for k in ("opened_at", "open_ts", "open_time", "ts", "timestamp"):
        v = parse_ts(row.get(k))
        if v is not None:
            return v
    return None


def pick_close_ts(row: Dict[str, Any]) -> Optional[float]:
    for k in ("closed_at", "close_ts", "close_time", "exit_ts", "ts", "timestamp"):
        v = parse_ts(row.get(k))
        if v is not None:
            return v
    return None


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", required=True)
    ap.add_argument("--top", type=int, default=50)
    ap.add_argument("--same-sec", type=float, default=1.0)
    ap.add_argument("--fast-sec", type=float, default=60.0)
    ap.add_argument("--eps", type=float, default=1e-9)
    args = ap.parse_args()

    rows: List[Dict[str, Any]] = []
    with open(args.file, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception:
                continue

    by_id: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    no_id = 0
    for r in rows:
        tid = get_trade_id(r)
        if not tid:
            no_id += 1
            continue
        by_id[tid].append(r)

    counters = Counter()
    examples: List[str] = []

    # stats for duration buckets
    buckets = Counter()

    for tid, rs in by_id.items():
        opens = [r for r in rs if is_open_row(r)]
        closes = [r for r in rs if is_close_row(r) and r not in opens]

        if opens and closes:
            counters["has_open_and_close_rows"] += 1
        if closes:
            counters["closed_trades"] += 1
        else:
            counters["openish_trades"] += 1

        # choose "best" open/close row (latest close, earliest open)
        open_row = min(opens, key=lambda r: pick_open_ts(r) or 9e18) if opens else None
        close_row = max(closes, key=lambda r: pick_close_ts(r) or -9e18) if closes else None

        if open_row and close_row:
            ot = pick_open_ts(open_row)
            ct = pick_close_ts(close_row)
            dur = seconds_between(ot, ct)
            if dur is not None:
                if dur <= args.same_sec:
                    counters["close_same_timestamp_<=same_sec"] += 1
                    if len(examples) < args.top:
                        reason = close_row.get("exit_reason") or close_row.get("reason")
                        examples.append(f"- {tid}: close within {dur:.2f}s (<= {args.same_sec}s) reason={reason}")
                if dur <= args.fast_sec:
                    counters["close_fast_<=fast_sec"] += 1

                # duration buckets
                if dur <= 1:
                    buckets["0-1s"] += 1
                elif dur <= 60:
                    buckets["1-60s"] += 1
                elif dur <= 300:
                    buckets["1-5m"] += 1
                elif dur <= 900:
                    buckets["5-15m"] += 1
                elif dur <= 3600:
                    buckets["15-60m"] += 1
                else:
                    buckets[">60m"] += 1

            # exact tp/sl checks (if fields exist)
            ep = open_row.get("entry_price")
            xp = close_row.get("exit_price")
            tp = close_row.get("take_price") or close_row.get("tp") or open_row.get("take_price") or open_row.get("tp")
            sl = close_row.get("stop_price") or close_row.get("sl") or open_row.get("stop_price") or open_row.get("sl")

            if f_eq(xp, tp, args.eps) and tp is not None:
                counters["exit_equals_take"] += 1
                if dur is not None and dur <= args.same_sec:
                    counters["instant_TP_exact"] += 1
            if f_eq(xp, sl, args.eps) and sl is not None:
                counters["exit_equals_stop"] += 1
                if dur is not None and dur <= args.same_sec:
                    counters["instant_SL_exact"] += 1

            if f_eq(ep, 50000.0, args.eps):
                counters["placeholder_entry_50000"] += 1
                if len(examples) < args.top:
                    examples.append(f"- {tid}: entry_price==50000 (placeholder/debug?)")

            sym = open_row.get("symbol") or close_row.get("symbol")
            if sym and sym.upper().startswith("DOT") and f_eq(ep, 50000.0, args.eps):
                counters["symbol_price_mismatch"] += 1
                if len(examples) < args.top:
                    examples.append(f"- {tid}: symbol-price mismatch {sym} entry={ep}")

    print("=== Trades JSONL Leak Analyzer v6 ===")
    print(f"file: {args.file}")
    print(f"rows: {len(rows)} | unique trade_id: {len(by_id)} | rows_without_trade_id: {no_id}")
    print()

    print("=== Summary (issue counters) ===")
    if counters:
        for k, v in counters.most_common():
            print(f"{k}: {v}")
    else:
        print("(no issues detected / or no closed trades recognized)")
    print()

    print("=== Duration buckets (by opened_at/closed_at) ===")
    if buckets:
        for k in ("0-1s","1-60s","1-5m","5-15m","15-60m",">60m"):
            if k in buckets:
                print(f"{k}: {buckets[k]}")
    else:
        print("(no duration data)")
    print()

    print(f"=== Examples (top {args.top}) ===")
    for e in examples[: args.top]:
        print(e)
    print()

    print("=== Notes ===")
    print("- For M5/M15 you should see 'close_same_timestamp_<=same_sec' drop vs 1m if same-candle leak was the cause.")
    print("- If exact TP/SL is still huge, you may still be evaluating future window starting on the entry candle.")
    print("- placeholder_entry_50000 / symbol_price_mismatch usually means a bad anchor/override or stale debug default.")


if __name__ == "__main__":
    main()
