#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Trades JSONL Leak Analyzer v8 (fixed)
- Robust to missing fields.
- Computes durations using opened_at/closed_at (ISO) or opened_at_ts/closed_at_ts (unix seconds).
- Adds close_within_tf counter (if tf_sec > 0).
"""

import argparse, json
from datetime import datetime, timezone


def parse_iso(s: str):
    try:
        # allow trailing Z
        s = s.replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        # normalize tz to UTC to avoid naive/aware subtraction issues
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def seconds_between(a, b):
    if a is None or b is None:
        return None
    try:
        return (b - a).total_seconds()
    except Exception:
        return None


def is_placeholder_entry(x):
    try:
        return float(x) == 50000.0
    except Exception:
        return False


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
    by_tid = {}
    no_tid = 0
    for r in rows:
        tid = r.get("trade_id")
        if tid is None:
            no_tid += 1
            continue
        by_tid.setdefault(str(tid), []).append(r)

    counters = {
        "has_open_and_close_rows": 0,
        "closed_trades": 0,
        "close_same_timestamp_<=same_sec": 0,
        "close_fast_<=fast_sec": 0,
        "close_within_tf": 0,  # <-- FIX: was missing
        "exit_equals_take": 0,
        "exit_equals_stop": 0,
        "placeholder_entry_50000": 0,
        "symbol_price_mismatch": 0,
    }

    duration_buckets = {"0-1s": 0, "1-60s": 0, "60s+": 0, "unknown": 0}
    examples = []

    for tid, rr in by_tid.items():
        opens = [
            r
            for r in rr
            if (str(r.get("event") or "").upper() in ("OPEN", "ENTRY"))
            or (r.get("is_open") is True)
        ]
        closes = [
            r
            for r in rr
            if (str(r.get("event") or "").upper() in ("CLOSE", "EXIT"))
            or (r.get("is_open") is False)
            # Heuristic: treat as close if exit fields present
            or (r.get("closed_at") is not None)
            or (r.get("exit_price") is not None)
            or (r.get("exit_reason") is not None)
        ]

        if opens and closes:
            counters["has_open_and_close_rows"] += 1

        # pick best open/close rows
        open_r = opens[0] if opens else (rr[0] if rr else None)
        close_r = closes[-1] if closes else None

        if not open_r or not close_r:
            continue
        counters["closed_trades"] += 1

        # duration
        odt = None
        cdt = None

        # prefer unix seconds if present
        ots = open_r.get("opened_at_ts") or open_r.get("open_ts")
        cts = close_r.get("closed_at_ts") or close_r.get("close_ts")

        if isinstance(ots, (int, float)) and isinstance(cts, (int, float)):
            # if someone passes ms by mistake, it will explode; keep as sec as you expect
            odt = datetime.fromtimestamp(int(ots), tz=timezone.utc)
            cdt = datetime.fromtimestamp(int(cts), tz=timezone.utc)
        else:
            o = (
                open_r.get("opened_at")
                or open_r.get("open_time")
                or open_r.get("timestamp")
            )
            c = (
                close_r.get("closed_at")
                or close_r.get("close_time")
                or close_r.get("timestamp")
            )
            if isinstance(o, str):
                odt = parse_iso(o)
            if isinstance(c, str):
                cdt = parse_iso(c)

        dur = seconds_between(odt, cdt)

        if dur is None:
            duration_buckets["unknown"] += 1
        else:
            # FIX: use counters, not issues
            if args.tf_sec and dur < (args.tf_sec - 1e-6):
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

        # exact tp/sl checks (only if values exist)
        exit_px = close_r.get("exit_price") or close_r.get("close_price")
        take = open_r.get("take_price") or open_r.get("tp_price") or open_r.get("take")
        stop = open_r.get("stop_price") or open_r.get("sl_price") or open_r.get("stop")

        def feq(a, b):
            try:
                return float(a) == float(b)
            except Exception:
                return False

        if take is not None and exit_px is not None and feq(exit_px, take):
            counters["exit_equals_take"] += 1
        if stop is not None and exit_px is not None and feq(exit_px, stop):
            counters["exit_equals_stop"] += 1

        entry_px = open_r.get("entry_price") or open_r.get("open_price")
        if is_placeholder_entry(entry_px):
            counters["placeholder_entry_50000"] += 1

        # naive symbol-price mismatch heuristic
        sym = open_r.get("symbol") or close_r.get("symbol")
        if sym and entry_px is not None:
            try:
                ep = float(entry_px)
                sym_u = str(sym).upper()
                # most alts not near 50k; flag if not BTC/ETH
                if sym_u not in ("BTCUSDT", "ETHUSDT") and ep > 10000:
                    counters["symbol_price_mismatch"] += 1
            except Exception:
                pass

        # collect examples
        if len(examples) < args.top:
            if (
                is_placeholder_entry(entry_px)
                or (dur is not None and dur <= args.same_sec)
                or (
                    take is not None
                    and exit_px is not None
                    and (feq(exit_px, take) or feq(exit_px, stop))
                )
            ):
                reason = close_r.get("reason") or close_r.get("exit_reason")
                examples.append((tid, dur, reason, entry_px, exit_px, take, stop, sym))

    print("=== Trades JSONL Leak Analyzer v8 (fixed) ===")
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
    for tid, dur, reason, entry_px, exit_px, take, stop, sym in examples:
        dur_s = "n/a" if dur is None else f"{dur:.2f}s"
        print(
            f"- {tid}: dur={dur_s} reason={reason} sym={sym} entry={entry_px} exit={exit_px} tp={take} sl={stop}"
        )

    print("\n=== Notes ===")
    print(
        "- If your simulator is candle-based, durations should mostly be >= timeframe seconds; "
        "massive 0-1s suggests timestamps are still wall-clock, not candle time."
    )
    print(
        "- A huge count of exit==TP/SL with 0-1s durations often means your future window still overlaps "
        "the entry candle or your time-stamping is not applied."
    )
    if args.tf_sec:
        print(
            f"- close_within_tf (< {args.tf_sec}s) is a strong hint you're allowing TP/SL to trigger inside the entry candle window."
        )


if __name__ == "__main__":
    main()
