#!/usr/bin/env python3
"""
analyze_trades_leaks_v2.py
A slightly smarter leak analyzer for the offline simulator after v8_2 fixes.

What it checks:
- open+close rows per trade_id
- placeholder entry patterns (50000)
- symbol-price mismatch (entry way off typical ranges for non-BTC/ETH)
- "instant close" based on candle-time duration (not wall-clock)
- exact TP/SL hits

Usage:
  python analyze_trades_leaks_v2.py --file trades.jsonl --top 50
"""

import argparse
import json
from collections import Counter, defaultdict
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple


def parse_iso(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    try:
        # tolerate Z
        s2 = s.replace("Z", "+00:00")
        return datetime.fromisoformat(s2)
    except Exception:
        return None


def load_jsonl(path: str) -> List[Dict[str, Any]]:
    rows = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            rows.append(json.loads(line))
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", required=True)
    ap.add_argument("--top", type=int, default=50)
    ap.add_argument("--instant-sec", type=float, default=60.0, help="<= this duration counted as instant (based on candle time)")
    args = ap.parse_args()

    rows = load_jsonl(args.file)

    by_id: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by_id[str(r.get("trade_id"))].append(r)

    uniq_ids = len(by_id)
    closed = 0
    openish = 0
    for tid, rs in by_id.items():
        # "closed" if any row has closed_at and exit_reason
        if any(r.get("closed_at") and r.get("exit_reason") for r in rs):
            closed += 1
        else:
            openish += 1

    issues = Counter()
    examples: List[str] = []

    for tid, rs in by_id.items():
        # count open+close pattern (2 rows is normal for your store)
        if len(rs) >= 2:
            issues["has_open_and_close_rows"] += 1

        # pick the "final" row as the one with closed_at if present else last
        final = next((r for r in reversed(rs) if r.get("closed_at")), rs[-1])
        opened = parse_iso(final.get("opened_at"))
        closed_at = parse_iso(final.get("closed_at"))
        reason = final.get("exit_reason")

        entry = final.get("entry_price")
        stop = final.get("stop_price")
        take = final.get("take_price")
        symbol = final.get("symbol")

        # placeholder entry
        if isinstance(entry, (int, float)) and float(entry) == 50000.0:
            issues["placeholder_entry_50000"] += 1
            if len(examples) < args.top:
                examples.append(f"- {tid}: entry_price==50000 (looks like placeholder / debug value)")

        # crude mismatch: non-BTC/ETH with absurd entry
        if symbol and isinstance(entry, (int, float)):
            e = float(entry)
            if symbol not in ("BTCUSDT", "ETHUSDT") and e > 10000:
                issues["symbol_price_mismatch"] += 1
                if len(examples) < args.top:
                    examples.append(f"- {tid}: symbol-price mismatch: {symbol} entry={e}")

        # exact exit equals stop/take
        if reason and isinstance(final.get("exit_price"), (int, float)):
            exit_p = float(final["exit_price"])
            if isinstance(take, (int, float)) and abs(exit_p - float(take)) < 1e-12:
                issues["exit_equals_take"] += 1
                if opened and closed_at:
                    dt = (closed_at - opened).total_seconds()
                    if dt <= args.instant_sec and reason == "TP":
                        issues["instant_TP_exact"] += 1
                        if len(examples) < args.top:
                            examples.append(f"- {tid}: instant TP exact in {dt:.2f}s -> likely same-candle hit or future-window includes entry candle")
            if isinstance(stop, (int, float)) and abs(exit_p - float(stop)) < 1e-12:
                issues["exit_equals_stop"] += 1
                if opened and closed_at:
                    dt = (closed_at - opened).total_seconds()
                    if dt <= args.instant_sec and reason == "SL":
                        issues["instant_SL_exact"] += 1
                        if len(examples) < args.top:
                            examples.append(f"- {tid}: instant SL exact in {dt:.2f}s -> likely same-candle hit or future-window includes entry candle")

        # instant close based on candle-time
        if opened and closed_at:
            dt = (closed_at - opened).total_seconds()
            if dt <= args.instant_sec:
                issues["instant_close_by_candle_time"] += 1
                if len(examples) < args.top:
                    examples.append(f"- {tid}: close within {dt:.2f}s (candle-time), reason={reason}")

    print("=== Trades JSONL Leak Analyzer v2 ===")
    print(f"file: {args.file}")
    print(f"rows: {len(rows)} | unique trade_id: {uniq_ids}")
    print(f"rows closed: {closed} | rows open-ish: {openish}\n")

    print("=== Summary (issue counters) ===")
    for k, v in issues.most_common():
        print(f"{k}: {v}")

    print(f"\n=== Examples (top {args.top}) ===")
    for ex in examples[: args.top]:
        print(ex)

    print("\n=== Notes ===")
    print("- If you run offline_walkforward_v8_2.py, 'instant_close_by_candle_time' should drop a lot (timestamps become candle-based).")
    print("- If 'instant_TP_exact/instant_SL_exact' still high, then your future window still overlaps entry candle somewhere else.")


if __name__ == "__main__":
    main()
