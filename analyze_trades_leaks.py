import json
import argparse
from datetime import datetime


def parse_iso(ts):
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except Exception:
        return None


def seconds_between(a, b):
    if not a or not b:
        return None
    return abs((b - a).total_seconds())


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--file", required=True)
    p.add_argument("--top", type=int, default=50)
    args = p.parse_args()

    rows = []
    with open(args.file) as f:
        for line in f:
            rows.append(json.loads(line))

    by_id = {}
    for r in rows:
        tid = r.get("trade_id")
        by_id.setdefault(tid, []).append(r)

    same_sec = 1.0
    fast_sec = 60.0

    counters = {
        "total_trades": 0,
        "closed_trades": 0,
        "close_same_timestamp_<=1s": 0,
        "close_fast_<=60s": 0,
    }

    examples = []

    for tid, items in by_id.items():
        open_row = next((x for x in items if x["side"] == "OPEN"), None)
        close_row = next((x for x in items if x["side"] == "CLOSE"), None)

        counters["total_trades"] += 1
        if not open_row or not close_row:
            continue

        counters["closed_trades"] += 1

        odt = parse_iso(open_row.get("opened_at"))
        cdt = parse_iso(close_row.get("closed_at"))
        dur = seconds_between(odt, cdt)

        if dur is not None:
            if dur <= same_sec:
                counters["close_same_timestamp_<=1s"] += 1
                examples.append((tid, dur))
            elif dur <= fast_sec:
                counters["close_fast_<=60s"] += 1

    print("\n=== Trades Leak Analysis ===")
    for k, v in counters.items():
        print(f"{k}: {v}")

    print("\n=== Examples (top) ===")
    for tid, dur in examples[: args.top]:
        print(f"- {tid}: close after {dur:.2f}s")

    print("\n=== Notes ===")
    print("- Для M5/M15 close_same_timestamp_<=1s має різко впасти")
    print("- fast_<=60s допустимо на низьких TF, але не має домінувати")


if __name__ == "__main__":
    main()
    
