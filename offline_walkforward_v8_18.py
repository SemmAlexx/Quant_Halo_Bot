#!/usr/bin/env python3
"""
offline_walkforward_v8_18.py

Patch v8_18_regime_softgovernor (FIXED for list-registry):
- build_registry_v2() in your repo returns LIST (not dict)
- StrategySelectorV2.pick() expects list-like registry (uses registry[0] fallback)
- We keep registry as LIST and implement safe name extraction for filtering/logging
- regime modes:
  - soft: never filters strategies, only adjusts leverage/risk defensively (recommended)
  - hard: filters strategy pool by regime
  - log: only logs regime metrics

Smart-Soft v4 (STRICT-SAFE):
- NEVER increases risk (hard assert)
- NEVER lifts tiny risk floor (e.g., 0.005 stays 0.005)
- can reduce risk/leverage defensively

Crash Guard v6e:
- NEVER increases risk (hard assert)
- logs:
  - [CRASH_GUARD_APPLY] only when changed=True
    * IMPORTANT: we print "risk A->B" ONLY when risk actually changes, otherwise "risk A"
      (so your awk checks won't be polluted by lev-only changes)
  - [CRASH_GUARD_HOT] when hot condition but no change (sampled by --log-every to avoid spam)

FIX (important):
- Future alignment j0 previously used synthetic tf_bucket_open_ts(i), which can misalign when using REAL timestamps.
  Now we align j0 by real timestamps when available (fallback to synthetic only if timestamps missing).
- DD governor indentation fixed: it must run regardless of CRASH_GUARD_HOT branch.

NEW FIX (timestamp string consistency):
- Some OPEN rows could keep "opened_at" as runtime-now while "opened_at_ts" is correct (from time_map).
  Added repair_iso_from_ts_fields(): forces opened_at/closed_at strings to match *_ts fields.

IMPORTANT FIX (DD_GOV_HARD must win):
- When DD_GOV_HARD triggers on ep=N, we latch "hard cap" for NEXT episode too (ep=N+1),
  to avoid timing/order artifacts where hard was logged in ep=N but CRASH_GUARD_APPLY in ep=N+1
  still shows risk->0.006.
- Also ensure risk_floor can NEVER exceed ddg_risk_cap.
- Remove duplicate second DD governor pass (it caused double [DD_GOV_HARD] logs and confusion).

NEW (quality / best result support):
- Anti-mono strategy escape hatch:
  If one strategy dominates picks in recent window, occasionally remove it (probabilistic) for 1 episode.
- Expose selector params via CLI: --min-trades, --winrate-floor, --explore-rate
"""

import argparse
import json
import os
import random
import tempfile
import re
import pandas as pd
import numpy as np

from collections import Counter, deque
from datetime import datetime, timezone

from loguru import logger

from bot_core.config.settings import load_settings
from bot_core.data.market_data import CandleRequest, OfflineCSVMarketData
from bot_core.data.resample_v2 import resample_ohlcv
from bot_core.data.trade_store_v2 import TradeStoreV2

# --- BYBIT FIX: stop calling Bybit client "BinanceClientWrapper" ---
# This keeps your script compatible even if the class inside bybit_client_v4.py
# is named either BybitClientWrapperV4 or BinanceClientWrapperV4.
try:
    from bot_core.exchange.bybit_client_v4 import (
        BybitClientWrapperV4 as BybitClientWrapper,
    )
except Exception:
    from bot_core.exchange.bybit_client_v4 import (
        BinanceClientWrapperV4 as BybitClientWrapper,
    )
# ---------------------------------------------------------------

from bot_core.learning.experience_store_v1 import ExperienceStoreV1
from bot_core.learning.policy_v2_risk_tuner import PolicyV2RiskTuner
from bot_core.learning.policy_v4_cooldown import PolicyV4Cooldown
from bot_core.learning.post_trade_analyzer_v1 import PostTradeAnalyzerV1
from bot_core.learning.recent_persist_v1 import merge_recent
from bot_core.learning.recent_tracker_v1 import update_recent
from bot_core.learning.strategy_selector_v2 import StrategySelectorV2
from bot_core.notifiers.telegram_notifier import TelegramNotifier
from bot_core.risk.risk_manager_v2 import RiskManagerV2
from bot_core.strategies.strategy_registry_v2 import build_registry_v2
from bot_core.trade_engine_v3 import TradeEngineV3


TOP20_USDTM = [
    "BTCUSDT",
    "ETHUSDT",
    "BNBUSDT",
    "SOLUSDT",
    "XRPUSDT",
    "ADAUSDT",
    "DOGEUSDT",
    "TRXUSDT",
    "TONUSDT",
    "AVAXUSDT",
    "DOTUSDT",
    "LINKUSDT",
    "MATICUSDT",
    "LTCUSDT",
    "BCHUSDT",
    "ATOMUSDT",
    "ETCUSDT",
    "FILUSDT",
    "APTUSDT",
    "NEARUSDT",
]


def tf_str_to_sec(tf: str) -> int:
    s = str(tf).strip().lower()
    m = re.match(r"^([0-9]+)\s*(min|m|hour|h)$", s)
    if not m:
        m2 = re.match(r"^([0-9]+)\s*(s|sec|second|seconds)$", s)
        if m2:
            return int(m2.group(1))
        raise ValueError(f"Bad --tf '{tf}'. Use like 1min/5min/15min/1h.")
    n = int(m.group(1))
    unit = m.group(2)
    if unit in ("min", "m"):
        return n * 60
    return n * 3600


def ts_to_iso(ts: int) -> str:
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat()


# =========================
# FIX 1970: REAL timestamps
# =========================
def _coerce_ts_seconds(x):
    if x is None:
        return None

    try:
        if isinstance(x, pd.Timestamp):
            if pd.isna(x):
                return None
            return int(x.timestamp())
    except Exception:
        pass

    try:
        if isinstance(x, datetime):
            return (
                int(x.replace(tzinfo=timezone.utc).timestamp())
                if x.tzinfo is None
                else int(x.timestamp())
            )
    except Exception:
        pass

    if isinstance(x, str):
        s = x.strip()
        if not s:
            return None
        try:
            dt = pd.to_datetime(s, utc=True, errors="raise")
            if isinstance(dt, pd.Timestamp) and not pd.isna(dt):
                return int(dt.timestamp())
        except Exception:
            return None

    try:
        v = float(x)
    except Exception:
        return None

    if not np.isfinite(v):
        return None

    iv = int(v)
    if iv > 10**17:  # ns
        return int(iv // 1_000_000_000)
    if iv > 10**14:  # us
        return int(iv // 1_000_000)
    if iv > 10**11:  # ms
        return int(iv // 1_000)
    return int(iv)


def _row_ts_seconds(df: pd.DataFrame, i: int) -> int | None:
    if df is None or len(df) == 0:
        return None
    if i < 0 or i >= len(df):
        return None

    row = df.iloc[i]
    CANDIDATE_KEYS = [
        "timestamp",
        "ts",
        "t",
        "open_time",
        "openTime",
        "time",
        "datetime",
        "date",
    ]

    for k in CANDIDATE_KEYS:
        if k in df.columns:
            ts = _coerce_ts_seconds(row.get(k))
            if ts is not None and ts > 0:
                return ts

    try:
        if isinstance(df.index, pd.DatetimeIndex):
            ts = _coerce_ts_seconds(df.index[i])
            if ts is not None and ts > 0:
                return ts
    except Exception:
        pass

    return None


def _bucket_open_from_ts(ts_sec: int, tf_sec: int) -> int:
    return int((int(ts_sec) // int(tf_sec)) * int(tf_sec))


def _bucket_close_from_ts(ts_sec: int, tf_sec: int) -> int:
    return int(_bucket_open_from_ts(ts_sec, tf_sec) + int(tf_sec))


def _minute_ts(i: int, base_sec: int = 60) -> int:
    return int(i) * int(base_sec)


def tf_bucket_open_ts(i: int, tf_sec: int, base_sec: int = 60) -> int:
    ts = _minute_ts(i, base_sec)
    return int(ts // int(tf_sec)) * int(tf_sec)


def tf_bucket_close_ts(i: int, tf_sec: int, base_sec: int = 60) -> int:
    return tf_bucket_open_ts(i, tf_sec, base_sec) + int(tf_sec)


def detect_market_regime(
    df_tf: pd.DataFrame, lookback: int, atr_n: int, atr_pct_thr: float, trend_thr: float
):
    n = 0 if df_tf is None else len(df_tf)
    if n < 5:
        return "MIXED", {"bars": n, "lb": 0, "an": 0, "atr_pct": None, "trend": None}

    lb = int(max(3, min(int(lookback), n - 2)))
    an = int(max(2, min(int(atr_n), n - 2)))

    closes = df_tf["close"].astype(float).to_numpy()
    highs = df_tf["high"].astype(float).to_numpy()
    lows = df_tf["low"].astype(float).to_numpy()

    prev_close = np.roll(closes, 1)
    prev_close[0] = closes[0]

    tr = np.maximum(
        highs - lows,
        np.maximum(np.abs(highs - prev_close), np.abs(lows - prev_close)),
    )

    atr_series = pd.Series(tr).rolling(an).mean().to_numpy()
    atr_last = (
        float(atr_series[-1])
        if not np.isnan(atr_series[-1])
        else float(np.mean(tr[-an:]))
    )

    price = float(closes[-1]) if closes[-1] else 0.0
    atr_pct = (atr_last / price) if price > 0 else 0.0

    anchor = float(closes[-lb - 1])
    trend_move = (abs(price - anchor) / anchor) if anchor else 0.0

    if trend_move >= float(trend_thr):
        regime = "TREND"
    elif (atr_pct <= float(atr_pct_thr)) and (trend_move < float(trend_thr)):
        regime = "RANGE"
    else:
        regime = "MIXED"

    info = {
        "bars": n,
        "lb": lb,
        "an": an,
        "atr": atr_last,
        "atr_pct": atr_pct,
        "trend": trend_move,
        "price": price,
    }
    return regime, info


def first_hit_walkforward(df_1m_future, side: str, stop: float, take: float):
    steps = 0
    for _, row in df_1m_future.iterrows():
        steps += 1
        high = float(row["high"])
        low = float(row["low"])

        if side == "LONG":
            hit_sl = low <= stop
            hit_tp = high >= take
            if hit_sl and hit_tp:
                return (
                    stop,
                    "SL",
                    "WalkForward: both hit same candle → worst-case SL.",
                    steps,
                )
            if hit_sl:
                return stop, "SL", "WalkForward: stop hit.", steps
            if hit_tp:
                return take, "TP", "WalkForward: take hit.", steps
        else:
            hit_sl = high >= stop
            hit_tp = low <= take
            if hit_sl and hit_tp:
                return (
                    stop,
                    "SL",
                    "WalkForward: both hit same candle → worst-case SL.",
                    steps,
                )
            if hit_sl:
                return stop, "SL", "WalkForward: stop hit.", steps
            if hit_tp:
                return take, "TP", "WalkForward: take hit.", steps

    last_close = float(df_1m_future.iloc[-1]["close"])
    return last_close, "TIME", "WalkForward: nothing hit → exit at last close.", steps


def _looks_like_close_row(r: dict) -> bool:
    ev = str(r.get("event") or r.get("type") or "").strip().upper()
    if ev in {"CLOSE", "CLOSED", "EXIT", "SELL", "BUY", "CLOSE_TRADE"}:
        return True
    if r.get("closed_at") is not None:
        return True
    if r.get("exit_price") is not None or r.get("exit") is not None:
        return True
    if r.get("reason") in {"TP", "SL", "TIME"}:
        return True
    return False


def normalize_trades_jsonl(path: str) -> None:
    if not path or not os.path.exists(path):
        return

    rows: list[dict] = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue

    by_id: dict[str, list[dict]] = {}
    for r in rows:
        tid = str(r.get("trade_id") or r.get("id") or "")
        if not tid:
            continue
        by_id.setdefault(tid, []).append(r)

    normalized: list[dict] = []
    for tid, grp in by_id.items():
        close_candidates = [g for g in grp if _looks_like_close_row(g)]
        open_candidates = [g for g in grp if g not in close_candidates]

        if not open_candidates and close_candidates:
            close_candidates_sorted = sorted(
                close_candidates,
                key=lambda x: (x.get("opened_at") or x.get("ts") or x.get("t") or 0),
            )
            open_candidates = [close_candidates_sorted[0]]
            close_candidates = close_candidates_sorted[1:]

        open_row = None
        if open_candidates:
            open_row = sorted(
                open_candidates,
                key=lambda x: (x.get("opened_at") or x.get("ts") or x.get("t") or 0),
            )[0]

        close_row = None
        if close_candidates:
            close_row = sorted(
                close_candidates,
                key=lambda x: (x.get("closed_at") or x.get("ts") or x.get("t") or 0),
            )[-1]
        else:
            rest = [g for g in grp if g is not open_row]
            if rest:
                close_row = rest[-1]

        if open_row is not None:
            ro = dict(open_row)
            ro["trade_id"] = tid
            ro["event"] = "OPEN"
            ro["is_open"] = True
            normalized.append(ro)
        if close_row is not None and close_row is not open_row:
            rc = dict(close_row)
            rc["trade_id"] = tid
            rc["event"] = "CLOSE"
            rc["is_open"] = False
            normalized.append(rc)

    d = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp_path = tempfile.mkstemp(prefix="trades_norm_", suffix=".jsonl", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            for r in normalized:
                out.write(json.dumps(r, ensure_ascii=False) + "\n")
        os.replace(tmp_path, path)
    finally:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass


def apply_trade_time_map(trades_path: str, time_map: dict) -> int:
    if not time_map or not os.path.exists(trades_path):
        return 0

    tmp_path = trades_path + ".tmp"
    touched = 0

    with open(trades_path, "r", encoding="utf-8") as f_in, open(
        tmp_path, "w", encoding="utf-8"
    ) as f_out:
        for line in f_in:
            line = line.strip()
            if not line:
                continue

            try:
                row = json.loads(line)
            except Exception:
                f_out.write(line + "\n")
                continue

            tid = row.get("trade_id")
            t = time_map.get(str(tid)) if tid else None

            if t:
                open_ts = int(t["open_ts"])
                close_ts = int(t["close_ts"])
                open_iso = ts_to_iso(open_ts)
                close_iso = ts_to_iso(close_ts)

                event = str(row.get("event") or "").upper()

                if event == "OPEN":
                    row["opened_at"] = open_iso
                    row["opened_at_ts"] = open_ts
                elif event == "CLOSE":
                    row["closed_at"] = close_iso
                    row["closed_at_ts"] = close_ts
                    row["opened_at"] = open_iso
                    row["opened_at_ts"] = open_ts
                else:
                    if row.get("is_open") is True:
                        row["opened_at"] = open_iso
                        row["opened_at_ts"] = open_ts
                    elif row.get("is_open") is False:
                        row["closed_at"] = close_iso
                        row["closed_at_ts"] = close_ts
                        row["opened_at"] = open_iso
                        row["opened_at_ts"] = open_ts

                touched += 1

            f_out.write(json.dumps(row, ensure_ascii=False) + "\n")

    os.replace(tmp_path, trades_path)
    return touched


def repair_iso_from_ts_fields(trades_path: str) -> int:
    if not trades_path or not os.path.exists(trades_path):
        return 0

    tmp_path = trades_path + ".tmp"
    changed = 0

    with open(trades_path, "r", encoding="utf-8") as f_in, open(
        tmp_path, "w", encoding="utf-8"
    ) as f_out:
        for line in f_in:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except Exception:
                f_out.write(line + "\n")
                continue

            before = json.dumps(row, sort_keys=True, ensure_ascii=False)

            ots = row.get("opened_at_ts")
            cts = row.get("closed_at_ts")

            if ots is not None:
                try:
                    row["opened_at"] = ts_to_iso(int(ots))
                except Exception:
                    pass

            if cts is not None:
                try:
                    row["closed_at"] = ts_to_iso(int(cts))
                except Exception:
                    pass

            after = json.dumps(row, sort_keys=True, ensure_ascii=False)
            if after != before:
                changed += 1

            f_out.write(json.dumps(row, ensure_ascii=False) + "\n")

    os.replace(tmp_path, trades_path)
    return changed


def _refresh_summary_for_picker(
    exp_store: ExperienceStoreV1, runtime_summary: dict
) -> dict:
    fresh = exp_store.load_summary()
    for k in ("recent", "cooldowns", "sl_streaks"):
        v = runtime_summary.get(k)
        if isinstance(v, dict) and v:
            fresh[k] = v
    return fresh


def _strategy_key(obj) -> str:
    name = (
        getattr(obj, "name", None)
        or getattr(obj, "key", None)
        or getattr(obj, "strategy", None)
        or getattr(obj, "strategy_name", None)
    )
    if not name:
        inst = getattr(obj, "instance", None)
        name = getattr(inst, "name", None) or getattr(inst, "strategy_name", None)
    if not name:
        name = str(obj)
    return str(name)


def _clamp(x: float, lo: float, hi: float) -> float:
    return max(float(lo), min(float(hi), float(x)))


def _apply_regime_soft_governor_v4(
    regime: str,
    rinfo: dict,
    strategy_name: str,
    leverage: int,
    risk: float,
    atr_pct_thr: float,
    trend_thr: float,
):
    EPS = 1e-12

    lev = int(leverage)
    r0 = float(risk)

    trend_set = {"simple_trend_v3_ema_rsi_atr", "trend_pullback_v1"}
    range_set = {"mean_reversion_atr_v1"}
    neutral_set = {"breakout_volatility_v1"}

    exposure_high = (r0 >= 0.011) or (lev >= 3)

    atr_pct = float((rinfo or {}).get("atr_pct") or 0.0)
    trend_mv = float((rinfo or {}).get("trend") or 0.0)

    range_conf = _clamp((atr_pct_thr / atr_pct) if atr_pct > 1e-12 else 0.0, 0.0, 3.0)
    trend_conf = _clamp((trend_mv / trend_thr) if trend_thr > 1e-12 else 0.0, 0.0, 3.0)

    if not exposure_high:
        note = f"regime={regime} exposure_high=False keep atr_pct={atr_pct:.6f} trend={trend_mv:.6f}"
        return lev, min(r0, 0.020), note

    if regime == "RANGE":
        lev_cap = 3
        risk_mul = _clamp(0.985 - 0.02 * (range_conf - 1.0), 0.94, 0.99)
    elif regime == "MIXED":
        lev_cap = 4
        risk_mul = 0.99
    else:
        lev_cap = 5
        risk_mul = 1.00

    mismatch_mul = 1.00

    if (
        regime == "RANGE"
        and (strategy_name in trend_set)
        and (strategy_name not in neutral_set)
    ):
        mismatch_mul = _clamp(0.98 - 0.03 * (range_conf - 1.0), 0.90, 0.98)
        if lev >= 3 and range_conf >= 1.2:
            lev_cap = min(lev_cap, 2)

    if regime == "TREND" and (strategy_name in range_set):
        mismatch_mul = _clamp(0.99 - 0.015 * (trend_conf - 1.0), 0.93, 0.99)

    bonus_mul = 1.00

    new_lev = int(min(lev, int(lev_cap)))
    candidate = r0 * float(risk_mul) * float(mismatch_mul) * float(bonus_mul)
    candidate = min(float(candidate), 0.020)

    if candidate > r0 + EPS:
        raise RuntimeError(
            f"REGIME attempted to increase risk: {r0:.6f} -> {candidate:.6f}"
        )

    new_risk = min(candidate, r0)

    note = (
        f"regime={regime} exposure_high=True lev_cap={lev_cap} "
        f"risk_mul={risk_mul:.3f} mismatch_mul={mismatch_mul:.3f} bonus_mul={bonus_mul:.3f} "
        f"atr_pct={atr_pct:.6f} trend={trend_mv:.6f} range_conf={range_conf:.2f} trend_conf={trend_conf:.2f}"
    )
    return new_lev, new_risk, note


def _safe_float(x, default=0.0) -> float:
    try:
        return float(x)
    except Exception:
        return float(default)


def _apply_crash_guard_soft(
    signal,
    risk_override: float,
    summary: dict,
    cooldown_policy,
    global_sl_streak: int,
    ddg_lev_cap=None,
    ddg_risk_cap=None,
):
    EPS = 1e-12

    lev0 = int(getattr(signal, "leverage", 1) or 1)
    r0 = _safe_float(risk_override, 0.01)

    strat_key = None
    strat_sl_streak = 0
    try:
        strat_key = cooldown_policy._key(signal)
        strat_sl_streak = int(
            (summary.get("sl_streaks", {}) or {}).get(strat_key, 0) or 0
        )
    except Exception:
        strat_sl_streak = 0

    new_lev = lev0
    new_risk = r0
    note_parts = []

    if (global_sl_streak >= 2) or (r0 >= 0.007 and lev0 >= 2):
        if new_lev > 1:
            new_lev = 1
            note_parts.append("ddg_cap_lev_to1")
        if new_risk > 0.006:
            new_risk = 0.006
            note_parts.append("ddg_cap_risk_to0.006")

    if global_sl_streak >= 3:
        if new_lev > 2:
            new_lev = 2
            note_parts.append("g3_cap_lev_to2")
        if new_risk > 0.011:
            new_risk = 0.011
            note_parts.append("g3_cap_risk_to0.011")

    if global_sl_streak >= 5:
        if new_lev > 2:
            new_lev = 2
            note_parts.append("g5_cap_lev_to2")
        if new_risk > 0.010:
            new_risk = 0.010
            note_parts.append("g5_cap_risk_to0.010")

    if strat_sl_streak >= 2:
        if new_lev > 3:
            new_lev = 3
            note_parts.append("s2_cap_lev_to3")
        if new_risk > 0.012:
            new_risk = 0.012
            note_parts.append("s2_cap_risk_to0.012")

    risk_floor = min(0.005, r0)
    if ddg_risk_cap is not None:
        risk_floor = min(risk_floor, float(ddg_risk_cap))

    new_risk = max(risk_floor, new_risk)

    if new_risk > r0 + EPS:
        raise RuntimeError(
            f"CRASH_GUARD attempted to increase risk: {r0:.6f} -> {new_risk:.6f}"
        )

    new_risk = min(new_risk, r0)

    note = (
        f"global_sl_streak={global_sl_streak} strat_sl_streak={strat_sl_streak}"
        + (f" key={strat_key}" if strat_key else "")
        + (" " + " ".join(note_parts) if note_parts else " no_change")
    )

    if ddg_lev_cap is not None:
        new_lev = min(new_lev, int(ddg_lev_cap))
    if ddg_risk_cap is not None:
        new_risk = min(float(new_risk), float(ddg_risk_cap))

    changed = (new_lev != lev0) or (abs(new_risk - r0) > EPS)
    return new_lev, float(new_risk), changed, note


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--episodes", type=int, default=200)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--limit1m", type=int, default=1200)
    ap.add_argument("--min-history", type=int, default=960)
    ap.add_argument("--lookahead", type=int, default=200)
    ap.add_argument("--tf", type=str, default="15min")
    ap.add_argument("--log-every", type=int, default=25)
    ap.add_argument("--trades-file", type=str, default="trades.jsonl")
    ap.add_argument("--log-file", type=str, default="bot_walkforward_v8.log")
    ap.add_argument("--no-normalize-trades", action="store_true")

    ap.add_argument("--min-tf-bars", type=int, default=60)

    ap.add_argument("--min-trades", type=int, default=20)
    ap.add_argument("--winrate-floor", type=float, default=0.45)
    ap.add_argument("--explore-rate", type=float, default=0.10)

    ap.add_argument("--dom-thr", type=float, default=0.70)
    ap.add_argument("--dom-pen", type=float, default=15.0)
    ap.add_argument("--dom-hardblock", action="store_true")

    ap.add_argument("--anti-mono", action="store_true", default=True)
    ap.add_argument("--no-anti-mono", action="store_true", help="Disable anti-mono")
    ap.add_argument("--anti-mono-window", type=int, default=200)
    ap.add_argument("--anti-mono-thr", type=float, default=0.92)
    ap.add_argument("--anti-mono-prob", type=float, default=0.25)

    ap.add_argument("--regime", action="store_true")
    ap.add_argument(
        "--regime-mode", type=str, default="soft", choices=["soft", "hard", "log"]
    )
    ap.add_argument("--regime-lookback", type=int, default=48)
    ap.add_argument("--regime-atr-n", type=int, default=14)
    ap.add_argument("--regime-atr-pct", type=float, default=0.007)
    ap.add_argument("--regime-trend", type=float, default=0.002)

    ap.add_argument(
        "--dd-on", action="store_true", help="Enable equity drawdown governor"
    )
    ap.add_argument(
        "--dd-soft", type=float, default=60.0, help="DD soft threshold (USDT)"
    )
    ap.add_argument(
        "--dd-hard", type=float, default=90.0, help="DD hard threshold (USDT)"
    )
    ap.add_argument(
        "--dd-recover",
        type=float,
        default=20.0,
        help="DD level to exit safe-mode (USDT)",
    )
    args = ap.parse_args()

    if bool(args.no_anti_mono):
        args.anti_mono = False

    tf_sec = tf_str_to_sec(args.tf)
    rng = random.Random(args.seed)

    logger.remove()
    # ВАЖЛИВО: залишаємо timestamps, але ТЕПЕР додаємо "winrate=" у файл через logger.info нижче
    logger.add(args.log_file, rotation="10 MB", level="INFO")

    settings = load_settings()
    notifier = TelegramNotifier(None, None)  # disabled

    # --- BYBIT FIX: use Bybit wrapper (import above) ---
    client = BybitClientWrapper(settings)
    # --------------------------------------------------

    store = TradeStoreV2(args.trades_file)
    md = OfflineCSVMarketData("data")

    registry = build_registry_v2()
    if not isinstance(registry, list):
        registry = (
            list(registry.values()) if isinstance(registry, dict) else list(registry)
        )

    exp_store = ExperienceStoreV1(data_dir="data", recent_window=100)
    analyzer = PostTradeAnalyzerV1(exp_store)

    selector = StrategySelectorV2(
        min_trades=int(args.min_trades),
        winrate_floor=float(args.winrate_floor),
        explore_rate=float(args.explore_rate),
        seed=args.seed,
        dominance_threshold=float(args.dom_thr),
        dominance_penalty=float(args.dom_pen),
        dominance_hardblock=bool(args.dom_hardblock),
    )

    cooldown = PolicyV4Cooldown(
        sl_streak_limit=3,
        cooldown_episodes=10,
        tiny_risk=0.006,
        tiny_leverage=1,
        use_tiny_mode=True,
        streak_scope="strategy",
    )
    risk_tuner = PolicyV2RiskTuner(enable_internal_cooldown=False)

    risk_v2 = RiskManagerV2(settings)
    engine = TradeEngineV3(client, risk_v2, store, notifier)

    summary = exp_store.load_summary()
    summary.setdefault("recent", {})
    summary.setdefault("cooldowns", {})
    summary.setdefault("sl_streaks", {})

    traded = blocked = no_setup = 0
    wins = losses = 0
    pnl_sum = 0.0
    global_sl_streak = 0

    reason_counter = Counter()
    side_counter = Counter()
    strat_counter = Counter()
    lev_counter = Counter()
    risk_counter = Counter()

    cache = {}
    time_map = {}

    REGIME_POOL = {
        "TREND": {
            "simple_trend_v3_ema_rsi_atr",
            "trend_pullback_v1",
            "breakout_volatility_v1",
        },
        "RANGE": {"mean_reversion_atr_v1", "breakout_volatility_v1"},
        "MIXED": None,
    }

    equity = 1000.0
    peak_equity = equity
    dd_safe = False

    dd_hard_latch = 0
    recent_picks = deque(maxlen=int(max(10, args.anti_mono_window)))

    for ep in range(1, args.episodes + 1):
        sym = rng.choice(TOP20_USDTM)

        if sym not in cache:
            df_full = md.load_ohlcv(
                CandleRequest(symbol=sym, timeframe="1m", limit=args.limit1m)
            )
            cache[sym] = df_full
        else:
            df_full = cache[sym]

        if df_full is None or len(df_full) < (args.min_history + args.lookahead + 10):
            no_setup += 1
            continue

        t_min = args.min_history
        t_max = len(df_full) - args.lookahead - 2
        if t_max <= t_min:
            no_setup += 1
            continue

        t = rng.randint(t_min, t_max)
        df_hist_1m = df_full.iloc[:t].copy()

        j0 = t + 1
        t_ts = _row_ts_seconds(df_full, t)
        if t_ts is not None:
            entry_bucket_open = _bucket_open_from_ts(t_ts, tf_sec)
            while j0 < len(df_full):
                j_ts = _row_ts_seconds(df_full, j0)
                if j_ts is None:
                    break
                if _bucket_open_from_ts(j_ts, tf_sec) != entry_bucket_open:
                    break
                j0 += 1
        else:
            entry_tf_open = tf_bucket_open_ts(t, tf_sec)
            while j0 < len(df_full) and tf_bucket_open_ts(j0, tf_sec) == entry_tf_open:
                j0 += 1

        df_future_1m = df_full.iloc[j0 : j0 + args.lookahead].copy()
        entry_1m_idx = t
        future_start_idx = j0

        if df_future_1m is None or len(df_future_1m) < 5:
            no_setup += 1
            continue

        df_tf = resample_ohlcv(df_hist_1m, args.tf)
        if len(df_tf) < int(args.min_tf_bars):
            no_setup += 1
            continue

        prefer_side = (
            "SHORT"
            if float(df_tf.iloc[-1]["close"]) < float(df_tf.iloc[-1]["open"])
            else "LONG"
        )

        summary = _refresh_summary_for_picker(exp_store, summary)

        regime = "MIXED"
        rinfo = {}
        use_registry = registry

        if bool(args.regime):
            regime, rinfo = detect_market_regime(
                df_tf=df_tf,
                lookback=int(args.regime_lookback),
                atr_n=int(args.regime_atr_n),
                atr_pct_thr=float(args.regime_atr_pct),
                trend_thr=float(args.regime_trend),
            )

            if args.regime_mode == "hard":
                allow = REGIME_POOL.get(regime, None)
                if allow is None:
                    filtered_registry = registry
                else:
                    filtered_registry = [
                        s for s in registry if _strategy_key(s) in allow
                    ]
                    if not filtered_registry:
                        filtered_registry = registry
                use_registry = filtered_registry
            else:
                use_registry = registry

            logger.info(
                f"[REGIME] ep={ep} sym={sym} regime={regime} "
                f"bars={rinfo.get('bars')} lb={rinfo.get('lb')} atr_n={rinfo.get('an')} "
                f"atr_pct={float(rinfo.get('atr_pct') or 0.0):.6f} "
                f"trend={float(rinfo.get('trend') or 0.0):.6f} "
                f"pool={len(use_registry)}/{len(registry)} mode={args.regime_mode}"
            )

        if bool(args.anti_mono) and len(recent_picks) >= max(
            20, int(args.anti_mono_window // 5)
        ):
            cnt = Counter(recent_picks)
            dom_name, dom_n = cnt.most_common(1)[0]
            share = dom_n / max(1, len(recent_picks))
            if share >= float(args.anti_mono_thr) and rng.random() < float(
                args.anti_mono_prob
            ):
                filtered = [s for s in use_registry if _strategy_key(s) != dom_name]
                if filtered:
                    logger.info(
                        f"[ANTI_MONO] ep={ep} dom={dom_name} share={share:.2%} "
                        f"pool {len(use_registry)}->{len(filtered)} prob={float(args.anti_mono_prob):.2f}"
                    )
                    use_registry = filtered

        chosen_strat, pick_info = selector.pick(use_registry, summary)
        logger.info(f"[PICK] ep={ep} sym={sym} {pick_info.reason}")

        signal = chosen_strat.instance.build_signal_from_candles(
            symbol=sym, df=df_tf, prefer_side=prefer_side
        )

        cd = cooldown.decide(signal, summary, ep)
        if cd.cooldown_until is not None:
            k = cooldown._key(signal)
            summary.setdefault("cooldowns", {})[k] = cd.cooldown_until
            summary.setdefault("sl_streaks", {})[k] = 0

        if not cd.allow:
            blocked += 1
            continue

        if cd.leverage is not None and cd.leverage != signal.leverage:
            signal.leverage = cd.leverage

        decision = risk_tuner.decide(signal, summary)
        if not decision.allow:
            blocked += 1
            continue

        if decision.leverage is not None and decision.leverage != signal.leverage:
            signal.leverage = decision.leverage

        risk_override = float(decision.risk_per_trade)
        if getattr(cd, "risk_per_trade", None) is not None:
            risk_override = float(cd.risk_per_trade)

        if bool(args.regime) and args.regime_mode == "soft":
            new_lev, new_risk, note = _apply_regime_soft_governor_v4(
                regime=regime,
                rinfo=rinfo,
                strategy_name=signal.strategy,
                leverage=int(signal.leverage),
                risk=float(risk_override),
                atr_pct_thr=float(args.regime_atr_pct),
                trend_thr=float(args.regime_trend),
            )
            if (new_lev != int(signal.leverage)) or (
                abs(new_risk - float(risk_override)) > 1e-12
            ):
                logger.info(
                    f"[REGIME_APPLY] ep={ep} sym={sym} strat={signal.strategy} "
                    f"lev {signal.leverage}->{new_lev} risk {risk_override:.4f}->{new_risk:.4f} {note}"
                )
            signal.leverage = int(new_lev)
            risk_override = float(new_risk)

        epx = float(signal.entry_price) if signal.entry_price is not None else None
        if epx is None or not (epx > 0):
            blocked += 1
            continue
        if abs(epx - 50000.0) < 1e-9:
            blocked += 1
            continue
        if signal.symbol != "BTCUSDT" and epx > 10000:
            blocked += 1
            continue

        strat_counter[signal.strategy] += 1
        lev_counter[str(signal.leverage)] += 1
        risk_counter[f"{risk_override:.3f}"] += 1

        balance_usdt = client.get_available_usdt_balance()

        lev_before = int(signal.leverage)
        risk_before = float(risk_override)

        ddg_lev_cap = None
        ddg_risk_cap = None

        if bool(args.dd_on):
            peak_equity = max(peak_equity, equity)
            dd = peak_equity - equity

            if (not dd_safe) and (dd >= float(args.dd_soft)):
                dd_safe = True
                logger.info(
                    f"[DD_GOV_ENTER] ep={ep} dd={dd:.2f} peak={peak_equity:.2f} equity={equity:.2f}"
                )

            if dd_safe and (dd <= float(args.dd_recover)):
                dd_safe = False
                logger.info(
                    f"[DD_GOV_EXIT] ep={ep} dd={dd:.2f} peak={peak_equity:.2f} equity={equity:.2f}"
                )

            if dd_safe:
                ddg_lev_cap = 1
                ddg_risk_cap = 0.006

            if dd >= float(args.dd_hard):
                ddg_lev_cap = 1
                ddg_risk_cap = 0.005
                dd_hard_latch = max(dd_hard_latch, 2)
                logger.info(f"[DD_GOV_HARD] ep={ep} dd={dd:.2f} -> lev=1 risk<=0.005")

        if dd_hard_latch > 0:
            ddg_lev_cap = 1
            ddg_risk_cap = 0.005

        new_lev, new_risk, changed, note = _apply_crash_guard_soft(
            signal=signal,
            risk_override=float(risk_override),
            summary=summary,
            cooldown_policy=cooldown,
            global_sl_streak=int(global_sl_streak),
            ddg_lev_cap=ddg_lev_cap,
            ddg_risk_cap=ddg_risk_cap,
        )

        hot = (
            (int(global_sl_streak) >= 2)
            or (int(signal.leverage) >= 4)
            or (float(risk_override) >= 0.013)
        )

        lev_changed = int(new_lev) != lev_before
        risk_changed = abs(float(new_risk) - risk_before) > 1e-12
        changed = bool(lev_changed or risk_changed)

        if changed:
            risk_part = (
                f"risk {risk_before:.4f}->{float(new_risk):.4f}"
                if risk_changed
                else f"risk {risk_before:.4f}"
            )
            logger.info(
                f"[CRASH_GUARD_APPLY] ep={ep} sym={sym} strat={signal.strategy} "
                f"lev {lev_before}->{int(new_lev)} {risk_part} {note}"
            )
            signal.leverage = int(new_lev)
            risk_override = float(new_risk)
        elif hot and (ep % int(args.log_every) == 0):
            logger.info(
                f"[CRASH_GUARD_HOT] ep={ep} sym={sym} strat={signal.strategy} "
                f"lev {lev_before} risk {risk_before:.4f} {note}"
            )

        if dd_hard_latch > 0:
            dd_hard_latch -= 1

        entry_future = float(df_full.iloc[t]["open"])
        sl_dist = abs(float(signal.entry_price) - float(signal.stop_price))
        tp_dist = abs(float(signal.take_price) - float(signal.entry_price))

        if signal.side == "LONG":
            stop_px = entry_future - sl_dist
            take_px = entry_future + tp_dist
        else:
            stop_px = entry_future + sl_dist
            take_px = entry_future - tp_dist

        entry_row_ts = _row_ts_seconds(df_full, entry_1m_idx)
        if entry_row_ts is None:
            open_ts = tf_bucket_close_ts(entry_1m_idx, tf_sec)
        else:
            open_ts = _bucket_close_from_ts(entry_row_ts, tf_sec)

        trade = engine.open_trade(
            symbol=signal.symbol,
            side=signal.side,
            strategy=signal.strategy,
            balance_usdt=balance_usdt,
            entry_price=entry_future,
            stop_price=stop_px,
            take_price=take_px,
            leverage=signal.leverage,
            notes=(signal.notes or "")
            + f"\nSelector: {pick_info.reason}\nPolicyV2: {decision.reason} risk={risk_override:.3f}\nRegime: {regime} mode={args.regime_mode}",
            risk_fraction_override=risk_override,
        )

        exit_price, reason, analysis, steps = first_hit_walkforward(
            df_future_1m, side=trade.side, stop=trade.stop_price, take=trade.take_price
        )

        exit_1m_idx = future_start_idx
        if steps > 0 and len(df_future_1m) > 0:
            hit_i = min(steps - 1, len(df_future_1m) - 1)
            exit_1m_idx = future_start_idx + hit_i

            exit_row_ts = _row_ts_seconds(df_full, exit_1m_idx)
            if exit_row_ts is None:
                close_ts = tf_bucket_close_ts(exit_1m_idx, tf_sec)
            else:
                close_ts = _bucket_close_from_ts(exit_row_ts, tf_sec)
        else:
            close_ts = open_ts

        min_close = open_ts + tf_sec
        if close_ts < min_close:
            close_ts = min_close

        trade.opened_at = ts_to_iso(open_ts)
        trade.closed_at = ts_to_iso(close_ts)

        time_map[str(trade.trade_id)] = {
            "open_ts": int(open_ts),
            "close_ts": int(close_ts),
        }

        analysis = (
            f"{analysis} steps={steps} window={len(df_future_1m)} "
            f"anchor_entry=t({t}) future_start={future_start_idx} exit_1m_idx={exit_1m_idx} "
            f"open_ts={open_ts} open_iso={ts_to_iso(open_ts)} "
            f"close_ts={close_ts} close_iso={ts_to_iso(close_ts)}"
        )

        engine.close_trade(
            trade, exit_price=exit_price, reason=reason, analysis=analysis
        )

        summary = update_recent(summary, reason)
        recent_local = summary.get("recent", {}) or {}
        cooldowns_local = summary.get("cooldowns", {}) or {}
        sl_streaks_local = summary.get("sl_streaks", {}) or {}

        summary2 = analyzer.record_closed_trade(
            trade=trade,
            exit_price=exit_price,
            reason=reason,
            analysis=analysis,
            scanner_reason="",
        )

        summary = merge_recent(summary2, recent_local)
        summary["cooldowns"] = cooldowns_local
        summary["sl_streaks"] = sl_streaks_local

        traded += 1
        pnl = float(trade.pnl_usdt or 0.0)
        pnl_sum += pnl
        equity += float(pnl)

        reason_counter[reason] += 1
        if reason == "SL":
            global_sl_streak += 1
        else:
            global_sl_streak = 0

        side_counter[trade.side] += 1
        if pnl >= 0:
            wins += 1
        else:
            losses += 1

        recent_picks.append(str(signal.strategy))

        # --------- ВАЖЛИВО: ТЕПЕР winrate=...% ПИШЕТЬСЯ У LOG-FILE ----------
        if ep % args.log_every == 0:
            wr = (wins / traded) if traded else 0.0
            avg = (pnl_sum / traded) if traded else 0.0
            msg = (
                f"[{ep}/{args.episodes}] traded={traded} blocked={blocked} no_setup={no_setup} "
                f"winrate={wr*100:.2f}% pnl_avg={avg:.4f}"
            )
            print(msg)
            logger.info(msg)
        # -------------------------------------------------------------------

    if not args.no_normalize_trades:
        try:
            normalize_trades_jsonl(args.trades_file)
            apply_trade_time_map(args.trades_file, time_map)
            repair_iso_from_ts_fields(args.trades_file)
        except Exception as e:
            print(f"[warn] trades postprocess failed: {e}")

    wr = (wins / traded) if traded else 0.0
    avg = (pnl_sum / traded) if traded else 0.0

    logger.info("=== WALKFORWARD DONE (v8_18 tf_sec + indices fixed) ===")
    logger.info(
        f"episodes={args.episodes} traded={traded} blocked={blocked}      no_setup={no_setup}"
    )
    logger.info(f"winrate={wr:.2%} pnl_sum={pnl_sum:.2f} pnl_avg={avg:.4f}")
    logger.info(f"Reasons: {dict(reason_counter)}")
    logger.info(f"Sides: {dict(side_counter)}")
    logger.info(f"Strategy picks: {dict(strat_counter)}")
    logger.info(f"Leverage dist: {dict(lev_counter)}")
    logger.info(f"Risk dist: {dict(risk_counter)}")
    logger.info(f"Saved: {args.log_file} + {args.trades_file} + experience      files")

    # --------- ВАЖЛИВО: ФІНАЛЬНИЙ РЯДОК ДЛЯ GREP ----------
    logger.info(
        f"winrate={wr*100:.2f}% pnl_sum={pnl_sum:.2f} pnl_avg={avg:.4f} traded={traded} blocked={blocked} no_setup={no_setup}"
    )
    logger.info(f"pnl_avg={avg:.4f}")  # щоб твій run_one завжди мав pnl_avg в кінці
    # ------------------------------------------------------


if __name__ == "__main__":
    main()
