#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

import analyze_trades_v1 as an


def _run(cmd: list[str]) -> tuple[int, str]:
    p = subprocess.run(cmd, capture_output=True, text=True)
    out = (p.stdout or "") + ("\n" + p.stderr if p.stderr else "")
    return p.returncode, out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--episodes", type=int, default=200)
    ap.add_argument(
        "--seeds", type=int, default=20, help="how many seeds to run (seed = 1..N)"
    )
    ap.add_argument("--script", type=str, default="offline_walkforward_v8_18.py")
    ap.add_argument("--out", type=str, default="sweep_results.csv")
    ap.add_argument(
        "--keep", action="store_true", help="keep per-seed trades/log files"
    )
    ap.add_argument(
        "--extra-args",
        type=str,
        default="",
        help='extra args string passed to walkforward script (supports quotes), e.g. --extra-args "--dd-on --regime"',
    )
    args = ap.parse_args()

    out_path = Path(args.out)
    rows: list[dict[str, Any]] = []

    # ✅ robust: respects quoted strings
    extra = shlex.split(args.extra_args) if args.extra_args else []

    # ✅ stable CSV columns regardless of first row being FAIL
    fields = [
        "seed",
        "episodes",
        "ok",
        "error",
        "trades",
        "winrate",
        "pnl_sum",
        "pnl_avg",
        "profit_factor",
        "max_drawdown_usdt",
        "best_win_streak",
        "best_loss_streak",
        "sharpe_like",
    ]

    for seed in range(1, args.seeds + 1):
        trades_file = f"trades_seed_{seed}.jsonl"
        log_file = f"bot_walkforward_seed_{seed}.log"

        # clean
        for fp in (trades_file, log_file):
            try:
                os.remove(fp)
            except OSError:
                pass

        cmd = [
            sys.executable,  # ✅ uses venv python
            args.script,
            "--episodes",
            str(args.episodes),
            "--seed",
            str(seed),
            "--trades-file",
            trades_file,
            "--log-file",
            log_file,
        ] + extra

        rc, out = _run(cmd)
        if rc != 0:
            err_preview = out.strip().splitlines()[-25:]
            rows.append(
                {
                    "seed": seed,
                    "episodes": args.episodes,
                    "ok": 0,
                    "error": f"rc={rc} | " + " / ".join(err_preview[:5]),
                    "trades": "",
                    "winrate": "",
                    "pnl_sum": "",
                    "pnl_avg": "",
                    "profit_factor": "",
                    "max_drawdown_usdt": "",
                    "best_win_streak": "",
                    "best_loss_streak": "",
                    "sharpe_like": "",
                }
            )
            print(f"[seed {seed}] FAIL rc={rc}")
            # helpful debug
            print("\n".join(err_preview))
            continue

        m = an.compute_metrics(trades_file)
        if m.get("trades", 0) == 0:
            rows.append(
                {
                    "seed": seed,
                    "episodes": args.episodes,
                    "ok": 0,
                    "error": "no closed trades",
                    "trades": "",
                    "winrate": "",
                    "pnl_sum": "",
                    "pnl_avg": "",
                    "profit_factor": "",
                    "max_drawdown_usdt": "",
                    "best_win_streak": "",
                    "best_loss_streak": "",
                    "sharpe_like": "",
                }
            )
            print(f"[seed {seed}] WARN no closed trades")
            continue

        pf = m["profit_factor"]
        if pf == float("inf"):
            pf = 999999.0

        row = {
            "seed": seed,
            "episodes": args.episodes,
            "ok": 1,
            "error": "",
            "trades": int(m["trades"]),
            "winrate": round(float(m["winrate"]), 6),
            "pnl_sum": round(float(m["pnl_sum"]), 6),
            "pnl_avg": round(float(m["pnl_avg"]), 6),
            "profit_factor": round(float(pf), 6),
            "max_drawdown_usdt": round(float(m["max_drawdown_usdt"]), 6),
            "best_win_streak": int(m["best_win_streak"]),
            "best_loss_streak": int(m["best_loss_streak"]),
            "sharpe_like": round(float(m["sharpe_like"]), 6),
        }
        rows.append(row)

        print(
            f"[seed {seed}] trades={row['trades']} wr={row['winrate']:.2%} "
            f"pnl_sum={row['pnl_sum']:.2f} mdd={row['max_drawdown_usdt']:.2f} pf={row['profit_factor']:.2f}"
        )

        if not args.keep:
            for fp in (trades_file, log_file):
                try:
                    os.remove(fp)
                except OSError:
                    pass

    # write CSV
    with out_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)

    print(f"\nSaved: {out_path}")


if __name__ == "__main__":
    main()
