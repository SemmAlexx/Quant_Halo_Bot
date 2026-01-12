import argparse
import os
import json
import subprocess
import time
from dataclasses import dataclass
from collections import Counter
import statistics as st


@dataclass
class WFConfig:
    n_runs: int
    horizon: int
    min_hist: int
    top_k: int
    shuffle_top: bool
    seed0: int
    purge: int
    embargo: int
    log_file: str
    trades_file: str


def run_once(cfg: WFConfig, seed: int) -> int:
    cmd = [
        "python",
        "-u",
        "run_bot.py",
        "--paper",
        "--log-file",
        cfg.log_file,
        "--trades-file",
        cfg.trades_file,
        "--horizon",
        str(cfg.horizon),
        "--min-hist",
        str(cfg.min_hist),
        "--top-k",
        str(cfg.top_k),
        "--seed",
        str(seed),
        "--purge",
        str(cfg.purge),
        "--embargo",
        str(cfg.embargo),
    ]

    if cfg.shuffle_top:
        cmd.append("--shuffle-top")

    p = subprocess.run(cmd, capture_output=True, text=True)

    if p.returncode != 0:
        tail = (p.stderr or p.stdout or "")[-800:]
        print(f"[FAIL seed={seed}] tail:\n{tail}\n")

    return p.returncode


def summarize(trades_path: str):
    reasons = Counter()
    pnl = []
    closed = 0
    lines = 0
    bad_json = 0

    with open(trades_path, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            lines += 1
            try:
                t = json.loads(line)
            except Exception:
                bad_json += 1
                continue

            if (
                t.get("closed_at")
                and t.get("exit_reason")
                and t.get("pnl_pct") is not None
            ):
                closed += 1
                reasons[t["exit_reason"]] += 1
                pnl.append(float(t["pnl_pct"]))

    print("\n=== SUMMARY v10 ===")
    print("file:", trades_path)
    print(f"lines: {lines} | bad_json: {bad_json}")
    print("closed:", closed)
    print("reasons:", dict(reasons))

    if pnl:
        pnl_sorted = sorted(pnl)

        def pct(p):
            if not pnl_sorted:
                return None
            i = int(round((p / 100.0) * (len(pnl_sorted) - 1)))
            i = max(0, min(len(pnl_sorted) - 1, i))
            return pnl_sorted[i]

        print("winrate%:", round(100 * sum(x > 0 for x in pnl) / len(pnl), 2))
        print("avg pnl%:", round(st.mean(pnl), 3))
        print("median pnl%:", round(st.median(pnl), 3))
        print("p10 pnl%:", round(pct(10), 3))
        print("p90 pnl%:", round(pct(90), 3))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=200)
    ap.add_argument("--horizon", type=int, default=12)
    ap.add_argument("--min-hist", type=int, default=40)
    ap.add_argument("--top-k", type=int, default=10)
    ap.add_argument("--shuffle-top", action="store_true")
    ap.add_argument("--seed0", type=int, default=3000)

    # v10 anti-leak knobs (15m bars)
    ap.add_argument(
        "--purge", type=int, default=4, help="15m bars gap between history and future"
    )
    ap.add_argument(
        "--embargo",
        type=int,
        default=0,
        help="15m bars embargo after close (reserved for future mode)",
    )

    # output dir
    ap.add_argument("--outdir", default="runs", help="Directory for logs/trades")

    args = ap.parse_args()

    os.makedirs(args.outdir, exist_ok=True)

    ts = time.strftime("%Y%m%d_%H%M%S")
    log_file = os.path.join(args.outdir, f"wf_v10_{ts}.log")
    trades_file = os.path.join(args.outdir, f"trades_wf_v10_{ts}.jsonl")

    print("log:", log_file)
    print("trades:", trades_file)

    cfg = WFConfig(
        n_runs=args.n,
        horizon=args.horizon,
        min_hist=args.min_hist,
        top_k=args.top_k,
        shuffle_top=args.shuffle_top,
        seed0=args.seed0,
        purge=args.purge,
        embargo=args.embargo,
        log_file=log_file,
        trades_file=trades_file,
    )

    fails = 0
    for i in range(cfg.n_runs):
        seed = cfg.seed0 + i
        rc = run_once(cfg, seed=seed)
        if rc != 0:
            fails += 1

    print("\nfails:", fails)
    summarize(trades_file)


if __name__ == "__main__":
    main()
