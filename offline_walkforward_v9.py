#!/usr/bin/env python3
import argparse
import json
import os
import statistics as st
import subprocess
import time
from collections import Counter, defaultdict
from glob import glob


def find_latest_csv_dir(default="data") -> str:
    # у тебе CSV лежать у ./data — лишаємо як є
    return default


def run_one(seed: int, args) -> int:
    cmd = [
        "python",
        "-u",
        "run_bot.py",
        "--paper",
        "--log-file",
        args.log_file,
        "--trades-file",
        args.trades_file,
        "--horizon",
        str(args.horizon),
        "--min-hist",
        str(args.min_hist),
        "--top-k",
        str(args.top_k),
    ]
    if args.shuffle_top:
        cmd.append("--shuffle-top")
    cmd += ["--seed", str(seed)]

    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        tail_err = (p.stderr or p.stdout or "")[-500:]
        print(f"[FAIL] seed={seed} rc={p.returncode}\n{tail_err}\n")
    return p.returncode


def parse_closed(trades_path: str):
    reasons = Counter()
    pnl = []
    by_symbol = Counter()
    by_strategy = Counter()

    with open(trades_path, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            try:
                t = json.loads(line)
            except Exception:
                continue
            if not (
                t.get("closed_at")
                and t.get("exit_reason")
                and t.get("pnl_pct") is not None
            ):
                continue
            reasons[t["exit_reason"]] += 1
            by_symbol[t.get("symbol", "?")] += 1
            by_strategy[t.get("strategy", "?")] += 1
            pnl.append(float(t["pnl_pct"]))

    return reasons, pnl, by_symbol, by_strategy


def summarize(reasons, pnl, by_symbol, by_strategy, topn=10):
    closed = len(pnl)
    print("\n=== SUMMARY v9 ===")
    print("closed:", closed)
    print("reasons:", dict(reasons))
    if closed:
        winrate = 100 * sum(x > 0 for x in pnl) / closed
        print("winrate%:", round(winrate, 2))
        print("avg pnl%:", round(st.mean(pnl), 4))
        print("median pnl%:", round(st.median(pnl), 4))
        print(
            "p10 pnl%:", round(st.quantiles(pnl, n=10)[0], 4) if closed >= 10 else "n/a"
        )
        print(
            "p90 pnl%:", round(st.quantiles(pnl, n=10)[8], 4) if closed >= 10 else "n/a"
        )

    print("\nTop symbols:")
    for s, n in by_symbol.most_common(topn):
        print(s, n)

    print("\nTop strategies:")
    for s, n in by_strategy.most_common(topn):
        print(s, n)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=200, help="How many paper runs")
    ap.add_argument("--seed0", type=int, default=1000, help="Start seed")
    ap.add_argument("--horizon", type=int, default=12)
    ap.add_argument("--min-hist", type=int, default=40)
    ap.add_argument("--top-k", type=int, default=10)
    ap.add_argument("--shuffle-top", action="store_true")
    ap.add_argument("--outdir", default="runs")
    args = ap.parse_args()

    os.makedirs(args.outdir, exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M%S")
    args.log_file = os.path.join(args.outdir, f"wf_v9_{ts}.log")
    args.trades_file = os.path.join(args.outdir, f"trades_wf_v9_{ts}.jsonl")

    print("log:", args.log_file)
    print("trades:", args.trades_file)

    fail = 0
    for i in range(args.n):
        seed = args.seed0 + i
        rc = run_one(seed, args)
        if rc != 0:
            fail += 1

    reasons, pnl, by_symbol, by_strategy = parse_closed(args.trades_file)
    print("\nfail:", fail)
    summarize(reasons, pnl, by_symbol, by_strategy, topn=10)

    return 0 if fail == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
