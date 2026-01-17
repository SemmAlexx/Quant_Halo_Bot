#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Trades JSONL Leak Analyzer v8.1 (fixed + more robust)

Fixes vs your v8:
- OPEN/CLOSE detection is much smarter (event/type/is_open + heuristics: closed_at/exit_reason/pnl/exit_price)
- Duration uses:
    1) opened_at_ts/closed_at_ts (auto-detect sec vs ms)
    2) ISO opened_at/closed_at
    3) fallback timestamp fields
- parse_iso adds tz (UTC) if missing, so subtraction is safe
- exit==TP/SL comparisons use epsilon (not exact float==)
- close_within_tf uses <= with epsilon and works even if timestamps are ms
- symbol mismatch uses upper() + BTC/ETH exceptions
- examples include FLAGS so you instantly see why a line was included

Usage:
  python analyze_trades_leaks_v8_1.py --file trades.jsonl --top 50 --tf_sec 900
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, Optional


def parse_iso(s: str) -> Optional[datetime]:
    if not s:
        return None
    try:
        s = s.replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def parse_unix_ts(x: Any) -> Optional[float]:
    """Return epoch seconds as float. Accepts seconds/ms, numeric strings."""
    if x is None:
        return None
    try:
        if isinstance(x, str):
            x = x.strip()
            if not x:
                return None
            x = float(x)
        if isinstance(x, (int, float)):
            v = float(x)
            # detect ms
            if v > 1e12:
                v /= 1000.0
            return v
    except Exception:
        return None
    return None


def seconds_between(a: Optional[datetime], b: Optional[datetime]) -> Optional[float]:
    if a is None or b is None:
        return None
    try:
        return (b - a).total_seconds()
    except Exception:
        return None


def f_eq(a: Any, b: Any, eps: float) -> bool:
    try:
        return abs(float(a) - float(b)) <= eps
    except Exception:
        return False


def is_placeholder_entry(x: Any, eps: float) -> bool:
    return f_eq(x, 50000.0, eps)


def norm_event(r: Dict[str, Any]) -> str:
    for k in ("event", "type", "action", "status", "kind"):
        v = r.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip().upper()
    return ""


def is_close_row(r: Dict[str, Any]) -> bool:
    ev = norm_event(r)
    if ev in {"CLOSE", "CLOSED", "EXIT"}:
        return True
    if r.get("is_open") is False:
        return True
    # Heuristics: close rows usually have one of these
    if r.get("closed_at") is not None or r.get("closed_at_ts") is not None:
        return True
    if r.get("exit_price") is not None or r.get("exit") is not None:
        return True
    if r.get("exit_reason") is not None or r.get("reason") is not None:
        return True
    if (
        r.get("pnl_usdt") is not None
        or r.get("pnl") is not None
        or r.get("pnl_pct") is not None
    ):
        return True
    return False


def is_open_row(r: Dict[str, Any]) -> bool:
    ev = norm_event(r)
    if ev in {"OPEN", "ENTRY"}:
        return True
    if r.get("is_open") is True:
        return True
    # Heuristic: has entry/opened markers and NOT close markers
    if (
        r.get("entry_price") is not None
        or r.get("opened_at") is not None
        or r.get("opened_at_ts") is not None
    ) and not is_close_row(r):
        return True
    return False


def pick_open_dt(r: Dict[str, Any]) -> Optional[datetime]:
    # 1) unix ts fields
    for k in ("opened_at_ts", "open_ts", "ts_open", "ts_open_ms", "open_time_ms"):
        v = parse_unix_ts(r.get(k))
        if v is not None:
            return datetime.fromtimestamp(v, tz=timezone.utc)

    # 2) iso fields
    for k in ("opened_at", "open_time", "timestamp_open"):
        v = r.get(k)
        if isinstance(v, str):
            dt = parse_iso(v)
            if dt:
                return dt

    # 3) fallback generic
    v = parse_unix_ts(r.get("timestamp") or r.get("ts") or r.get("time"))
    if v is not None:
        return datetime.fromtimestamp(v, tz=timezone.utc)

    return None


def pick_close_dt(r: Dict[str, Any]) -> Optional[datetime]:
    # 1) unix ts fields
    for k in (
        "closed_at_ts",
        "close_ts",
        "ts_close",
        "ts_close_ms",
        "close_time_ms",
        "exit_ts",
    ):
        v = parse_unix_ts(r.get(k))
        if v is not None:
            return datetime.fromtimestamp(v, tz=timezone.utc)

    # 2) iso fields
    for k in ("closed_at", "close_time", "timestamp_close"):
        v = r.get(k)
        if isinstance(v, str):
            dt = parse_iso(v)
            if dt:
                return dt

    # 3) fallback generic
    v = parse_unix_ts(r.get("timestamp") or r.get("ts") or r.get("time"))
    if v is not None:
        return datetime.fromtimestamp(v, tz=timezone.utc)

    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", required=True)
    ap.add_argument("--top", type=int, default=50)
    ap.add_argument("--same_sec", type=float, default=1.0)
    ap.add_argument("--fast_sec", type=float, default=60.0)
    ap.add_argument(
        "--tf_sec",
        type=float,
        default=0.0,
        help="timeframe seconds (e.g., 300 for 5m, 900 for 15m). If >0, counts closes faster than one candle.",
    )
    ap.add_argument("--eps", type=float, default=1e-9, help="float compare epsilon")
    args = ap.parse_args()

    path = args.file
    rows = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception:
                continue

    # group by trade_id
    by_tid: Dict[str, list] = defaultdict(list)
    no_tid = 0
    for r in rows:
        tid = r.get("trade_id")
        if tid is None:
            no_tid += 1
            continue
        by_tid[str(tid)].append(r)

    counters = {
        "has_open_and_close_rows": 0,
        "closed_trades": 0,
        "openish_trades": 0,
        "close_same_timestamp_<=same_sec": 0,
        "close_fast_<=fast_sec": 0,
        "close_within_tf": 0,
        "exit_equals_take": 0,
        "exit_equals_stop": 0,
        "placeholder_entry_50000": 0,
        "symbol_price_mismatch": 0,
    }

    duration_buckets = {"0-1s": 0, "1-60s": 0, "60s+": 0, "unknown": 0}
    examples = []

    for tid, rr in by_tid.items():
        opens = [r for r in rr if is_open_row(r)]
        closes = [r for r in rr if is_close_row(r)]

        if opens and closes:
            counters["has_open_and_close_rows"] += 1

        open_r = opens[0] if opens else (rr[0] if rr else None)
        close_r = closes[-1] if closes else None

        if not open_r or not close_r:
            counters["openish_trades"] += 1
            continue

        counters["closed_trades"] += 1

        # duration
        odt = pick_open_dt(open_r)
        cdt = pick_close_dt(close_r)
        dur = seconds_between(odt, cdt)

        if dur is None:
            duration_buckets["unknown"] += 1
        else:
            # within timeframe candle?
            if args.tf_sec and dur <= (args.tf_sec + 1e-6):
                counters["close_within_tf"] += 1
            if dur <= args.same_sec:
                counters["close_same_timestamp_<=same_sec"] += 1
            if dur <= args.fast_sec:
                counters["close_fast_<=fast_sec"] += 1

            if dur <= 1.0:
                duration_buckets["0-1s"] += 1
            elif dur <= 60.0:
                duration_buckets["1-60s"] += 1
            else:
                duration_buckets["60s+"] += 1

        # exact-ish tp/sl checks
        exit_px = (
            close_r.get("exit_price")
            if close_r.get("exit_price") is not None
            else close_r.get("close_price")
        )
        take = (
            open_r.get("take_price")
            if open_r.get("take_price") is not None
            else open_r.get("tp_price") or open_r.get("take")
        )
        stop = (
            open_r.get("stop_price")
            if open_r.get("stop_price") is not None
            else open_r.get("sl_price") or open_r.get("stop")
        )

        if take is not None and exit_px is not None and f_eq(exit_px, take, args.eps):
            counters["exit_equals_take"] += 1
        if stop is not None and exit_px is not None and f_eq(exit_px, stop, args.eps):
            counters["exit_equals_stop"] += 1

        entry_px = (
            open_r.get("entry_price")
            if open_r.get("entry_price") is not None
            else open_r.get("open_price")
        )
        if is_placeholder_entry(entry_px, args.eps):
            counters["placeholder_entry_50000"] += 1

        # naive symbol-price mismatch heuristic
        sym = (open_r.get("symbol") or close_r.get("symbol") or "").upper()
        if sym and entry_px is not None:
            try:
                ep = float(entry_px)
                if sym not in ("BTCUSDT", "ETHUSDT") and ep > 10000:
                    counters["symbol_price_mismatch"] += 1
            except Exception:
                pass

        # examples: only if something suspicious
        if len(examples) < args.top:
            flags = []
            if dur is not None and dur <= args.same_sec:
                flags.append("same_ts_close")
            if args.tf_sec and dur is not None and dur <= (args.tf_sec + 1e-6):
                flags.append("within_tf")
            if (
                take is not None
                and exit_px is not None
                and f_eq(exit_px, take, args.eps)
            ):
                flags.append("exit==TP")
            if (
                stop is not None
                and exit_px is not None
                and f_eq(exit_px, stop, args.eps)
            ):
                flags.append("exit==SL")
            if is_placeholder_entry(entry_px, args.eps):
                flags.append("placeholder_entry")
            if sym and entry_px is not None:
                try:
                    if sym not in ("BTCUSDT", "ETHUSDT") and float(entry_px) > 10000:
                        flags.append("sym_price_mismatch")
                except Exception:
                    pass

            if flags:
                reason = close_r.get("reason") or close_r.get("exit_reason")
                examples.append(
                    (
                        tid,
                        dur,
                        reason,
                        entry_px,
                        exit_px,
                        take,
                        stop,
                        sym,
                        ",".join(flags),
                    )
                )

    print("=== Trades JSONL Leak Analyzer v8.1 ===")
    print(f"file: {path}")
    print(
        f"rows: {len(rows)} | unique trade_id: {len(by_tid)} | rows_without_trade_id: {no_tid}"
    )

    print("\n=== Summary (issue counters) ===")
    for k, v in counters.items():
        print(f"{k}: {v}")

    print("\n=== Duration buckets (by opened_at/closed_at) ===")
    for k, v in duration_buckets.items():
        print(f"{k}: {v}")

    print(f"\n=== Examples (top {args.top}) ===")
    for tid, dur, reason, entry_px, exit_px, take, stop, sym, flags in examples:
        dur_s = "n/a" if dur is None else f"{dur:.2f}s"
        print(
            f"- {tid}: dur={dur_s} flags={flags} reason={reason} sym={sym} "
            f"entry={entry_px} exit={exit_px} tp={take} sl={stop}"
        )

    print("\n=== Notes ===")
    print(
        "- If your simulator is candle-based, durations should mostly be >= timeframe seconds; "
        "a lot of 0-1s suggests timestamps are still wall-clock OR open/close are stamped with same candle time."
    )
    print(
        "- If close_within_tf is huge on M5/M15, you are probably evaluating TP/SL on the entry candle (future window overlap)."
    )


if __name__ == "__main__":
    main()
