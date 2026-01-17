#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import json
import argparse
from datetime import datetime, timezone


def parse_iso(ts):
    if not ts or not isinstance(ts, str):
        return None
    try:
        ts = ts.replace("Z", "+00:00")
        dt = datetime.fromisoformat(ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def seconds_between(a, b):
    if not a or not b:
        return None
    try:
        return (b - a).total_seconds()
    except Exception:
        return None


def is_close_row(r: dict) -> bool:
    ev = str(r.get("event") or r.get("type") or r.get("action") or "").strip().upper()
    if ev in {"CLOSE", "CLOSED", "EXIT"}:
        return True
    if r.get("is_open") is False:
        return True
    # heuristic signals of close row
    if r.get("closed_at") is not None:
        return True
    if r.get("exit_price") is not None:
        return True
    if r.get("exit_reason") is not None or r.get("reason") is not None:
        return True
    if r.get("pnl_usdt") is not None or r.get("pnl") is not None:
        return True
    return False


def is_open_row(r: dict) -> bool:
    ev = str(r.get("event") or r.get("type") or r.get("action") or "").strip().upper()
    if ev in {"OPEN", "ENTRY", "ENTER"}:
        return True
    if r.get("is_open") is True:
        return True
    # heuristic: has entry/open time but no exit markers
    if (
        r.get("entry_price") is not None or r.get("opened_at") is not None
    ) and not is_close_row(r):
        return True
    return False


def pick_open_row(items):
    opens = [x for x in items if is_open_row(x)]
    if opens:
        # earliest opened_at
        def k(x):
            dt = parse_iso(x.get("opened_at") or x.get("open_time") or "")
            return dt.timestamp() if dt else 9e18

        opens.sort(key=k)
        return opens[0]
    # fallback: first row
    return items[0] if items else None


def pick_close_row(items):
    closes = [x for x in items if is_close_row(x)]
    if closes:
        # latest closed_at
        def k(x):
            dt = parse_iso(x.get("closed_at") or x.get("close_time") or "")
            return dt.timestamp() if dt else -9e18

        closes.sort(key=k)
        return closes[-1]
    return None


def bucketize(dur):
    if dur is None:
        return "unknown"
    if dur <= 1:
        return "0-1s"
    if dur <= 60:
        return "1-60s"
    if dur <= 300:
        return "1-5m"
    if dur <= 900:
        return "5-15m"
    if dur <= 3600:
        return "15-60m"
    return ">60m"


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--file", required=True)
    p.add_argument("--top", type=int, default=50)
    p.add_argument("--same-sec", type=float, default=1.0)
    p.add_argument("--fast-sec", type=float, default=60.0)
    p.add_argument(
        "--tf-sec",
        type=float,
        default=0.0,
        help="timeframe seconds (e.g., 300, 900). If >0, counts closes within 1 candle.",
    )
    args = p.parse_args()

    rows = []
    bad_lines = 0
    with open(args.file, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception:
                bad_lines += 1
                continue

    by_id = {}
    no_id = 0
    for r in rows:
        tid = r.get("trade_id")
        if tid is None:
            no_id += 1
            continue
        by_id.setdefault(str(tid), []).append(r)

    counters = {
        "total_trade_ids": 0,
        "closed_trades": 0,
        f"close_same_timestamp_<={args.same_sec}s": 0,
        f"close_fast_<={args.fast_sec}s": 0,
        "close_within_tf": 0,
    }

    buckets = {
        "0-1s": 0,
        "1-60s": 0,
        "1-5m": 0,
        "5-15m": 0,
        "15-60m": 0,
        ">60m": 0,
        "unknown": 0,
    }

    examples = []

    for tid, items in by_id.items():
        counters["total_trade_ids"] += 1

        open_row = pick_open_row(items)
        close_row = pick_close_row(items)
        if not open_row or not close_row:
            continue

        counters["closed_trades"] += 1

        odt = parse_iso(open_row.get("opened_at") or open_row.get("open_time"))
        cdt = parse_iso(close_row.get("closed_at") or close_row.get("close_time"))
        dur = seconds_between(odt, cdt)

        # if negative duration -> treat as unknown (can be separately flagged if you want)
        if dur is not None and dur < 0:
            dur = None

        buckets[bucketize(dur)] += 1

        if dur is not None:
            if args.tf_sec and dur < (args.tf_sec - 1e-6):
                counters["close_within_tf"] += 1

            if dur <= args.same_sec:
                counters[f"close_same_timestamp_<={args.same_sec}s"] += 1
                if len(examples) < args.top:
                    examples.append((tid, dur))
            elif dur <= args.fast_sec:
                counters[f"close_fast_<={args.fast_sec}s"] += 1

    print("\n=== Trades Leak Analysis (robust) ===")
    print(f"file: {args.file}")
    print(
        f"rows: {len(rows)} | trade_ids: {len(by_id)} | no_trade_id_rows: {no_id} | bad_json_lines: {bad_lines}\n"
    )

    for k, v in counters.items():
        print(f"{k}: {v}")

    print("\n=== Duration buckets ===")
    for k in ["0-1s", "1-60s", "1-5m", "5-15m", "15-60m", ">60m", "unknown"]:
        print(f"{k}: {buckets.get(k, 0)}")

    print("\n=== Examples (top) ===")
    for tid, dur in examples[: args.top]:
        print(f"- {tid}: close after {dur:.2f}s")

    print("\n=== Notes ===")
    print(
        "- Для M5/M15 close_same_timestamp має різко впасти, якщо timestamps правильні (candle-based)."
    )
    print(
        "- close_within_tf (якщо --tf-sec заданий) підказує, що TP/SL може тригеритись в межах entry-candle."
    )
    print("- fast<=60s інколи ок на 1m, але на 5m/15m не має домінувати.")


if __name__ == "__main__":
    main()
