#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import math
import os
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple


def parse_dt(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    # Handles "2025-12-27T07:50:10.703739" and "...Z"
    try:
        if s.endswith("Z"):
            return datetime.fromisoformat(s.replace("Z", "+00:00"))
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            # assume UTC if naive
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def safe_float(x: Any) -> Optional[float]:
    try:
        if x is None:
            return None
        return float(x)
    except Exception:
        return None


def read_jsonl(path: str) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    with open(path, "r", encoding="utf-8") as f:
        for i, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception as e:
                raise RuntimeError(f"Bad JSON on line {i}: {e}\n{line[:200]}") from e
    return rows


def is_closed(t: Dict[str, Any]) -> bool:
    return (
        bool(t.get("closed_at"))
        or (t.get("exit_reason") is not None)
        or (t.get("exit_price") is not None)
    )


def duration_seconds(t: Dict[str, Any]) -> Optional[float]:
    o = parse_dt(t.get("opened_at"))
    c = parse_dt(t.get("closed_at"))
    if not o or not c:
        return None
    return (c - o).total_seconds()


def approx_equal(
    a: Optional[float], b: Optional[float], rel: float = 1e-9, abs_: float = 1e-9
) -> bool:
    if a is None or b is None:
        return False
    return abs(a - b) <= max(abs_, rel * max(abs(a), abs(b)))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", default="trades.jsonl", help="Path to trades jsonl")
    ap.add_argument(
        "--top", type=int, default=30, help="How many suspicious examples to print"
    )
    args = ap.parse_args()

    if not os.path.exists(args.file):
        print(f"❌ Not found: {args.file}")
        return 2

    rows = read_jsonl(args.file)
    if not rows:
        print("❌ No rows")
        return 2

    by_id: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in rows:
        tid = str(r.get("trade_id") or "")
        if not tid:
            tid = f"_NO_ID_{len(by_id)+1}"
        by_id[tid].append(r)

    # Global stats
    n_rows = len(rows)
    n_ids = len(by_id)
    closed_rows = sum(1 for r in rows if is_closed(r))
    open_rows = n_rows - closed_rows

    print("=== Trades JSONL Leak Analyzer v1 ===")
    print(f"file: {args.file}")
    print(f"rows: {n_rows} | unique trade_id: {n_ids}")
    print(f"rows closed: {closed_rows} | rows open-ish: {open_rows}")
    print()

    # Counters / findings
    issues = Counter()
    suspicious_examples: List[Tuple[str, str]] = []

    # Heuristics
    INSTANT_SEC = 1.0  # close within 1s
    PLACEHOLDER_PRICE = 50000.0  # your sample leak

    for tid, lst in by_id.items():
        # sort by opened_at then closed_at then fallback
        def key_fn(x: Dict[str, Any]) -> Tuple:
            o = parse_dt(x.get("opened_at")) or datetime.min.replace(
                tzinfo=timezone.utc
            )
            c = parse_dt(x.get("closed_at")) or datetime.min.replace(
                tzinfo=timezone.utc
            )
            return (o, c, 0 if is_closed(x) else 1)

        lst_sorted = sorted(lst, key=key_fn)

        # Basic duplication signals
        if len(lst_sorted) > 2:
            issues["trade_id_has_>2_rows"] += 1
            suspicious_examples.append(
                (
                    tid,
                    f"trade_id has {len(lst_sorted)} rows (expected 1 open + 1 close max)",
                )
            )

        # detect exact duplicate lines (same content)
        seen_hashes = set()
        dup_count = 0
        for r in lst_sorted:
            h = json.dumps(r, sort_keys=True, ensure_ascii=False)
            if h in seen_hashes:
                dup_count += 1
            else:
                seen_hashes.add(h)
        if dup_count:
            issues["exact_duplicate_rows"] += dup_count
            suspicious_examples.append((tid, f"has {dup_count} exact duplicate row(s)"))

        # classify open/close rows
        open_like = [r for r in lst_sorted if not is_closed(r)]
        closed_like = [r for r in lst_sorted if is_closed(r)]

        if open_like and closed_like:
            issues["has_open_and_close_rows"] += 1
        elif closed_like and not open_like:
            issues["close_without_open_row"] += 1
            suspicious_examples.append((tid, "has close row(s) but no open row"))
        elif open_like and not closed_like:
            issues["open_without_close_row"] += 1

        # Inspect closed rows for "instant" closes and placeholder prices
        for r in closed_like:
            dur = duration_seconds(r)
            if dur is not None and dur <= INSTANT_SEC:
                issues["instant_close_<=1s"] += 1
                suspicious_examples.append(
                    (tid, f"instant close in {dur:.6f}s reason={r.get('exit_reason')}")
                )

            entry = safe_float(r.get("entry_price"))
            stop = safe_float(r.get("stop_price"))
            take = safe_float(r.get("take_price"))
            exitp = safe_float(r.get("exit_price"))

            # Placeholder entry
            if entry is not None and approx_equal(
                entry, PLACEHOLDER_PRICE, rel=0.0, abs_=1e-9
            ):
                issues["placeholder_entry_50000"] += 1
                suspicious_examples.append(
                    (tid, "entry_price==50000 (looks like placeholder / debug value)")
                )

            # Exit equals stop/take exactly (common in sim) + instant close => usually “future window is wrong”
            if exitp is not None and stop is not None and approx_equal(exitp, stop):
                issues["exit_equals_stop"] += 1
            if exitp is not None and take is not None and approx_equal(exitp, take):
                issues["exit_equals_take"] += 1

            if dur is not None and dur <= INSTANT_SEC and exitp is not None:
                if stop is not None and approx_equal(exitp, stop):
                    issues["instant_SL_exact"] += 1
                    suspicious_examples.append(
                        (
                            tid,
                            "instant SL exact -> likely simulator hits SL on same candle / wrong anchor",
                        )
                    )
                if take is not None and approx_equal(exitp, take):
                    issues["instant_TP_exact"] += 1
                    suspicious_examples.append(
                        (
                            tid,
                            "instant TP exact -> likely simulator hits TP on same candle / wrong anchor",
                        )
                    )

            # Sanity: SL/TP distances
            if entry and stop and take:
                sl_dist = abs(entry - stop)
                tp_dist = abs(take - entry)
                if sl_dist <= 0 or tp_dist <= 0:
                    issues["bad_sl_or_tp_distance"] += 1
                    suspicious_examples.append(
                        (tid, f"bad distances sl={sl_dist} tp={tp_dist}")
                    )
                else:
                    rr = tp_dist / sl_dist if sl_dist > 0 else math.inf
                    if rr < 1.0:
                        issues["rr_lt_1"] += 1

            # Symbol/price mismatch quick heuristic:
            sym = str(r.get("symbol") or "")
            if sym.endswith("USDT") and entry is not None:
                # DOT/other low-price coins with entry ~50000 is impossible
                if (
                    sym
                    in (
                        "DOTUSDT",
                        "SOLUSDT",
                        "APTUSDT",
                        "ADAUSDT",
                        "XRPUSDT",
                        "AVAXUSDT",
                        "LINKUSDT",
                        "LTCUSDT",
                    )
                    and entry > 1000
                ):
                    issues["symbol_price_mismatch"] += 1
                    suspicious_examples.append(
                        (tid, f"symbol-price mismatch: {sym} entry={entry}")
                    )

    # Print summary
    print("=== Summary (issue counters) ===")
    for k, v in issues.most_common():
        print(f"{k}: {v}")
    print()

    # Print a few examples (dedup)
    print(f"=== Examples (top {args.top}) ===")
    seen = set()
    out = 0
    for tid, msg in suspicious_examples:
        key = (tid, msg)
        if key in seen:
            continue
        seen.add(key)
        print(f"- {tid}: {msg}")
        out += 1
        if out >= args.top:
            break

    print()
    print("=== What these usually mean (fast interpretation) ===")
    print(
        "- placeholder_entry_50000 OR symbol_price_mismatch -> десь підставляється debug entry замість реального (anchor/override)."
    )
    print(
        "- instant_* exact (<=1s) -> симулятор закриває на першій же свічці future-window (часто через неправильний anchor або включення entry-свічки у future)."
    )
    print(
        "- trade_id_has_>2_rows / exact_duplicate_rows -> десь пишеш у store двічі (open/close або повторні close)."
    )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
