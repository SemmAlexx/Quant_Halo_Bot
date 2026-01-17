#!/usr/bin/env python3
"""
Trades JSONL Leak Analyzer v6.1 (robust, fixed)

Fixes vs your v6:
- get_event() no longer reads `side` (LONG/SHORT is not an event)
- is_close_row() is stricter (avoids misclassifying OPEN rows as CLOSE just because exit_price exists)
- pick_open_ts/pick_close_ts now prefer *_ts / *_ts_ms fields (opened_at_ts/closed_at_ts etc.)
- closes filtering uses object id (safe against equal dicts)
- duration buckets include <=0s and unknown
"""
from __future__ import annotations

import argparse
import json
import math
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional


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
    """Return epoch seconds as float if possible. Accepts epoch seconds/ms, iso strings, numeric strings."""
    if x is None:
        return None
    if isinstance(x, (int, float)):
        v = float(x)
        # detect ms
        if v > 1e12:
            v /= 1000.0
        return v
    if isinstance(x, str):
        s = x.strip()
        if not s:
            return None
        dt = parse_iso(s)
        if dt:
            return dt.timestamp()
        # numeric as string (sec or ms)
        try:
            v = float(s)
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
        fa = float(a)
        fb = float(b)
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
    # NOTE: do NOT read `side` here (LONG/SHORT is not an event)
    for k in ("event", "type", "action", "kind", "status"):
        v = row.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip().upper()
    return ""


def is_open_row(row: Dict[str, Any]) -> bool:
    ev = get_event(row)
    if any(x in ev for x in ("OPEN", "ENTRY", "ENTER")):
        return True
    if row.get("is_open") is True:
        return True
    # heuristic: has entry/opened markers but no strong close markers
    if row.get("entry_price") is not None and not is_close_row(row):
        return True
    if row.get("opened_at") is not None and not is_close_row(row):
        return True
    return False


def is_close_row(row: Dict[str, Any]) -> bool:
    ev = get_event(row)
    if any(x in ev for x in ("CLOSE", "CLOSED", "EXIT")):
        return True
    if row.get("is_open") is False:
        return True

    # Strong close signals
    if row.get("closed_at") is not None or row.get("closed_at_ts") is not None:
        return True
    if row.get("pnl_usdt") is not None or row.get("pnl") is not None:
        return True

    reason = row.get("exit_reason") or row.get("reason")
    if reason is not None:
        return True

    # exit_price alone is weak and can be placeholder on OPEN rows
    return False


def pick_open_ts(row: Dict[str, Any]) -> Optional[float]:
    # Prefer explicit numeric timestamps first (ms or sec)
    for k in (
        "opened_at_ts",
        "ts_open_ms",
        "open_ts",
        "open_time_ms",
        "ts_open",
    ):
        v = parse_ts(row.get(k))
        if v is not None:
            return v

    # Then ISO / generic
    for k in ("opened_at", "open_time", "ts", "timestamp"):
        v = parse_ts(row.get(k))
        if v is not None:
            return v
    return None


def pick_close_ts(row: Dict[str, Any]) -> Optional[float]:
    for k in (
        "closed_at_ts",
        "ts_close_ms",
        "close_ts",
        "close_time_ms",
        "ts_close",
        "exit_ts",
    ):
        v = parse_ts(row.get(k))
        if v is not None:
            return v

    for k in ("closed_at", "close_time", "ts", "timestamp"):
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

    buckets = Counter()

    for tid, rs in by_id.items():
        opens = [r for r in rs if is_open_row(r)]
        open_ids = {id(r) for r in opens}
        closes = [r for r in rs if is_close_row(r) and id(r) not in open_ids]

        if opens and closes:
            counters["has_open_and_close_rows"] += 1
        if closes:
            counters["closed_trades"] += 1
        else:
            counters["openish_trades"] += 1

        open_row = min(opens, key=lambda r: pick_open_ts(r) or 9e18) if opens else None
        close_row = (
            max(closes, key=lambda r: pick_close_ts(r) or -9e18) if closes else None
        )

        if open_row and close_row:
            ot = pick_open_ts(open_row)
            ct = pick_close_ts(close_row)
            dur = seconds_between(ot, ct)

            # duration buckets
            if dur is not None:
                if dur <= 0:
                    buckets["<=0s"] += 1
                elif dur <= 1:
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
            else:
                buckets["unknown"] += 1

            if dur is not None:
                if dur <= args.same_sec:
                    counters["close_same_timestamp_<=same_sec"] += 1
                    if len(examples) < args.top:
                        reason = close_row.get("exit_reason") or close_row.get("reason")
                        examples.append(
                            f"- {tid}: close within {dur:.2f}s (<= {args.same_sec}s) reason={reason}"
                        )
                if dur <= args.fast_sec:
                    counters["close_fast_<=fast_sec"] += 1

            # exact tp/sl checks (if fields exist)
            ep = open_row.get("entry_price")
            xp = close_row.get("exit_price")
            tp = (
                close_row.get("take_price")
                or close_row.get("tp")
                or open_row.get("take_price")
                or open_row.get("tp")
            )
            sl = (
                close_row.get("stop_price")
                or close_row.get("sl")
                or open_row.get("stop_price")
                or open_row.get("sl")
            )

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

            # quick symbol/price mismatch heuristic (not leak, but data bug indicator)
            sym = open_row.get("symbol") or close_row.get("symbol")
            if sym and sym.upper() not in ("BTCUSDT", "ETHUSDT"):
                try:
                    if ep is not None and float(ep) > 10000:
                        counters["symbol_price_mismatch"] += 1
                        if len(examples) < args.top:
                            examples.append(
                                f"- {tid}: symbol-price mismatch {sym} entry={ep}"
                            )
                except Exception:
                    pass

    print("=== Trades JSONL Leak Analyzer v6.1 ===")
    print(f"file: {args.file}")
    print(
        f"rows: {len(rows)} | unique trade_id: {len(by_id)} | rows_without_trade_id: {no_id}"
    )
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
        order = ("<=0s", "0-1s", "1-60s", "1-5m", "5-15m", "15-60m", ">60m", "unknown")
        for k in order:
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
    print("- Main red flag: close_same_timestamp_<=same_sec (<= 1s by default).")
    print(
        "- If exact TP/SL is huge AND same-timestamp is huge, your future window likely overlaps entry candle."
    )
    print(
        "- placeholder_entry_50000 / symbol_price_mismatch usually means bad anchor/override or stale debug default."
    )


if __name__ == "__main__":
    main()
