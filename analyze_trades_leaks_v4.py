#!/usr/bin/env python3
"""Trades JSONL Leak Analyzer v4

What's new in v4:
- Recognizes more close-row schemas beyond event/type == CLOSE (e.g., CLOSED/EXIT)
  and also uses heuristics (presence of closed_at/exit_price/reason).
- Main red-flag bucket: close_same_timestamp_<=same_sec (default <= 1s).
"""

import argparse
import json
from collections import Counter, defaultdict
from datetime import datetime


def parse_iso(ts: str):
    if not ts:
        return None
    try:
        # tolerate Z
        ts2 = ts.replace("Z", "+00:00")
        return datetime.fromisoformat(ts2)
    except Exception:
        return None


def _reason(r: dict) -> str:
    return (
        str(r.get("exit_reason") or r.get("reason") or r.get("exit") or "")
        .strip()
        .upper()
    )


def is_close_row(r: dict) -> bool:
    ev = str(r.get("event") or r.get("type") or "").strip().upper()

    # NOTE: DO NOT treat BUY/SELL as close by default (often order side, not exit)
    if ev in {"CLOSE", "CLOSED", "EXIT", "CLOSE_TRADE"}:
        return True

    if r.get("is_open") is False:
        return True

    # Heuristic signals of a close row
    if (
        r.get("closed_at")
        or (r.get("exit_price") is not None)
        or (r.get("exit") is not None)
    ):
        return True

    rr = _reason(r)
    if rr in {"TP", "SL", "TIME", "TIMEOUT"}:
        return True

    if r.get("pnl_usdt") is not None or r.get("pnl") is not None:
        return True

    return False


def is_open_row(r: dict) -> bool:
    ev = str(r.get("event") or r.get("type") or "").strip().upper()
    if ev == "OPEN" or r.get("is_open") is True:
        return True

    # Heuristic: open rows usually have entry/opened... without exit/closed markers.
    if (
        r.get("entry_price") is not None or r.get("opened_at") is not None
    ) and not is_close_row(r):
        return True

    return False


def sec(dt):
    return dt.total_seconds()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", required=True, help="trades.jsonl file")
    ap.add_argument(
        "--top", type=int, default=50, help="how many example lines to print"
    )
    ap.add_argument(
        "--same_sec",
        type=float,
        default=1.0,
        help="<= this seconds => suspicious same-timestamp close",
    )
    ap.add_argument(
        "--fast_sec",
        type=float,
        default=60.0,
        help="<= this seconds => fast close bucket (not necessarily leak)",
    )
    args = ap.parse_args()

    rows = []
    with open(args.file, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception:
                pass

    trade_ids = [r.get("trade_id") for r in rows if r.get("trade_id")]
    uniq = len(set(trade_ids))

    by_id = defaultdict(list)
    for r in rows:
        tid = r.get("trade_id")
        if tid:
            by_id[tid].append(r)

    counters = Counter()
    examples = []

    # duration histogram buckets
    buckets = Counter()

    def bucketize(s):
        if s is None:
            return "unknown"
        if s <= 0:
            return "0s"
        if s <= 1:
            return "0-1s"
        if s <= 60:
            return "1-60s"
        if s <= 300:
            return "1-5m"
        if s <= 900:
            return "5-15m"
        if s <= 3600:
            return "15-60m"
        return ">60m"

    closed_count = 0
    openish = 0

    for tid, rs in by_id.items():
        # Expect open + close (tolerate other schemas)
        has_open = any(is_open_row(r) for r in rs)
        has_close = any(is_close_row(r) for r in rs)
        if has_open and has_close:
            counters["has_open_and_close_rows"] += 1

        # Pick best open: earliest opened_at if possible
        open_candidates = [r for r in rs if is_open_row(r)]
        close_candidates = [r for r in rs if is_close_row(r)]

        def _opened_dt(r):
            v = (
                r.get("opened_at")
                or r.get("open_time")
                or r.get("ts_open")
                or r.get("timestamp_open")
            )
            return parse_iso(v) if isinstance(v, str) else None

        def _closed_dt(r):
            v = (
                r.get("closed_at")
                or r.get("close_time")
                or r.get("ts_close")
                or r.get("timestamp_close")
            )
            return parse_iso(v) if isinstance(v, str) else None

        open_row = None
        if open_candidates:
            open_row = min(open_candidates, key=lambda r: _opened_dt(r) or datetime.min)

        close_row = None
        if close_candidates:
            close_row = max(
                close_candidates, key=lambda r: _closed_dt(r) or datetime.min
            )

        if not close_row:
            openish += 1
            continue
        closed_count += 1

        o = open_row or close_row

        opened_at = (
            o.get("opened_at")
            or o.get("open_time")
            or o.get("ts_open")
            or o.get("timestamp_open")
        )
        closed_at = (
            close_row.get("closed_at")
            or close_row.get("close_time")
            or close_row.get("ts_close")
            or close_row.get("timestamp_close")
        )

        odt = parse_iso(opened_at) if isinstance(opened_at, str) else None
        cdt = parse_iso(closed_at) if isinstance(closed_at, str) else None

        dur = None
        if odt and cdt:
            dur = sec(cdt - odt)
            buckets[bucketize(dur)] += 1

            if dur <= args.same_sec:
                counters["close_same_timestamp_<=same_sec"] += 1
                examples.append(
                    f"{tid}: close within {dur:.2f}s (<= {args.same_sec}s) reason={_reason(close_row)}"
                )
            if dur <= args.fast_sec:
                counters["close_fast_<=fast_sec"] += 1

        # exact TP/SL checks
        try:
            exit_price = (
                float(close_row.get("exit_price"))
                if close_row.get("exit_price") is not None
                else None
            )
            take = (
                float(close_row.get("take_price"))
                if close_row.get("take_price") is not None
                else None
            )
            stop = (
                float(close_row.get("stop_price"))
                if close_row.get("stop_price") is not None
                else None
            )
            entry = (
                float(o.get("entry_price"))
                if o.get("entry_price") is not None
                else None
            )
        except Exception:
            exit_price = take = stop = entry = None

        if (
            exit_price is not None
            and take is not None
            and abs(exit_price - take) < 1e-9
        ):
            counters["exit_equals_take"] += 1
            if dur is not None and dur <= args.same_sec:
                counters["instant_TP_exact"] += 1

        if (
            exit_price is not None
            and stop is not None
            and abs(exit_price - stop) < 1e-9
        ):
            counters["exit_equals_stop"] += 1
            if dur is not None and dur <= args.same_sec:
                counters["instant_SL_exact"] += 1

        if entry is not None and abs(entry - 50000.0) < 1e-9:
            counters["placeholder_entry_50000"] += 1
            examples.append(f"{tid}: entry_price==50000 (placeholder/debug?)")

        sym = (o.get("symbol") or close_row.get("symbol") or "").upper()
        if sym and entry is not None and sym != "BTCUSDT" and entry > 10000:
            counters["symbol_price_mismatch"] += 1
            examples.append(f"{tid}: symbol-price mismatch {sym} entry={entry}")

    print("=== Trades JSONL Leak Analyzer v4 ===")
    print(f"file: {args.file}")
    print(f"rows: {len(rows)} | unique trade_id: {uniq}")
    print(f"rows closed: {closed_count} | rows open-ish: {openish}\n")

    print("=== Summary (issue counters) ===")
    for k, v in counters.most_common():
        print(f"{k}: {v}")
    print()

    print("=== Duration buckets (by opened_at/closed_at) ===")
    for k in ["0s", "0-1s", "1-60s", "1-5m", "5-15m", "15-60m", ">60m", "unknown"]:
        if k in buckets:
            print(f"{k}: {buckets[k]}")
    print()

    print(f"=== Examples (top {args.top}) ===")
    for line in examples[: args.top]:
        print("- " + line)

    print("\n=== Notes ===")
    print(
        f"- Use close_same_timestamp_<=same_sec (<= {args.same_sec}s) as the main 'leak / same-candle' red flag."
    )
    print(
        f"- close_fast_<=fast_sec (<= {args.fast_sec}s) is just a 'fast close' bucket; on 1m simulation it's often normal."
    )
    print(
        "- placeholder_entry_50000 / symbol_price_mismatch usually means a bad anchor/override or stale debug default."
    )


if __name__ == "__main__":
    main()
