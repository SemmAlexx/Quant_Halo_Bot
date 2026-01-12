#!/usr/bin/env python3
"""
offline_walkforward_v8_7.py
- Fixes "instant TP/SL" leak by starting future window at t+1 (entry candle excluded).
- Fixes "instant_close_<=1s" artifact by stamping opened_at/closed_at from candle time (not wall-clock).
- Keeps v8 behavior: cooldown policy (PolicyV4Cooldown) + risk tuner (PolicyV2RiskTuner).

Usage:
  python offline_walkforward_v8_7.py --episodes 200 --seed 42

v8_6 change:
  - Normalize trades.jsonl at the end of the run so close rows are detectable by
    analyzers (adds/repairs `event` and `is_open` fields).
"""

import argparse
import json
import os
import random
import tempfile
from collections import Counter
from datetime import datetime, timezone
def parse_tf_to_sec(tf: str) -> int:
    """Parse timeframe strings like '1min', '5min', '15min', '1h', '4h' to seconds."""
    s = str(tf).strip().lower()
    m = re.match(r'^(\d+)\s*(min|m|h|d)$', s)
    if not m:
        # common aliases
        if s in ("1m","1min","1minute"): return 60
        if s in ("5m","5min","5minute"): return 300
        if s in ("15m","15min","15minute"): return 900
        if s in ("30m","30min","30minute"): return 1800
        if s in ("1h","1hr","1hour"): return 3600
        raise ValueError(f"bad tf: {tf}")
    n = int(m.group(1))
    unit = m.group(2)
    if unit in ("min","m"):
        return n*60
    if unit == "h":
        return n*3600
    if unit == "d":
        return n*86400
    raise ValueError(f"bad tf: {tf}")



def tf_str_to_sec(tf: str) -> int:
    """Convert timeframe strings like '1min', '5min', '15min', '1h' to seconds."""
    s = str(tf).strip().lower()
    m = re.match(r"^([0-9]+)\s*(min|m|hour|h)$", s)
    if not m:
        # allow '5m', '15m', '60s'?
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
    """UTC ISO-8601 for unix seconds."""
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat()


# v8_12: robust candle time helpers (avoid RangeIndex -> 0/1/2 sec timestamps)
def _infer_epoch_seconds(v) -> int:
    """Convert index/column value to epoch seconds (best-effort)."""
    try:
        # pandas Timestamp / datetime-like
        if hasattr(v, "timestamp"):
            v = int(v.timestamp())
        # numeric strings
        if isinstance(v, str):
            if v.strip().isdigit():
                v = int(v.strip())
            else:
                return 0
        if isinstance(v, (int, float)):
            v = int(v)
            # ns/us/ms -> seconds
            if v > 10_000_000_000_000_000:  # ns
                return v // 1_000_000_000
            if v > 10_000_000_000_000:      # us
                return v // 1_000_000
            if v > 10_000_000_000:          # ms
                return v // 1_000
            return v
        return 0
    except Exception:
        return 0


def candle_open_ts(df, i: int, fallback_step_sec: int) -> int:
    """Best-effort candle open timestamp (epoch seconds)."""
    # Common OHLCV columns
    for col in ("open_time", "open_ts", "timestamp", "ts", "time"):
        if col in df.columns:
            return _infer_epoch_seconds(df.iloc[i][col])

    # DatetimeIndex
    try:
        if hasattr(df.index, "to_pydatetime"):
            v = df.index[i]
            return _infer_epoch_seconds(v)
    except Exception:
        pass

    # Numeric index (might be epoch, or RangeIndex)
    try:
        v = df.index[i]
        ts = _infer_epoch_seconds(v)
        if ts != 0 and ts < 10_000_000_000:  # plausible seconds
            return ts
    except Exception:
        pass

    # Fallback: treat index position as candle number
    return int(i) * int(fallback_step_sec)


def candle_close_ts(df, i: int, candle_sec: int) -> int:
    """Candle close timestamp (epoch seconds)."""
    return candle_open_ts(df, i, candle_sec) + int(candle_sec)


# --- TF bucket helpers (df_full is 1m; we map minute index -> TF candle times) ---
def _minute_ts(i: int, base_sec: int = 60) -> int:
    return int(i) * int(base_sec)

def tf_bucket_open_ts(i: int, tf_sec: int, base_sec: int = 60) -> int:
    ts = _minute_ts(i, base_sec)
    return int(ts // int(tf_sec)) * int(tf_sec)

def tf_bucket_close_ts(i: int, tf_sec: int, base_sec: int = 60) -> int:
    return tf_bucket_open_ts(i, tf_sec, base_sec) + int(tf_sec)


from typing import Any, Optional

from loguru import logger

from bot_core.config.settings import load_settings
from bot_core.data.market_data import CandleRequest, OfflineCSVMarketData
from bot_core.data.resample_v2 import resample_ohlcv
from bot_core.data.trade_store_v2 import TradeStoreV2
from bot_core.exchange.binance_client import BinanceClientWrapper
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


def _to_iso(ts: Any) -> Optional[str]:
    """
    Best-effort: convert a candle timestamp (index or column) to ISO string.
    Supports datetime, pandas Timestamp, int/float ms/sec, or string.
    """
    if ts is None:
        return None
    try:
        # pandas Timestamp has to_pydatetime
        if hasattr(ts, "to_pydatetime"):
            ts = ts.to_pydatetime()
        if isinstance(ts, datetime):
            return ts.isoformat()
        if isinstance(ts, (int, float)):
            # heuristic: treat >= 10^12 as ms, else seconds
            if ts >= 1_000_000_000_000:
                return datetime.fromtimestamp(ts / 1000.0, tz=timezone.utc).isoformat()
            return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
        if isinstance(ts, str):
            return ts
    except Exception:
        return None
    return None


def _candle_time(df_full, idx: int) -> Optional[str]:
    """
    Gets candle time from:
      - df_full.index[idx] if available
      - df_full.iloc[idx]["timestamp"] or ["open_time"] if present
    """
    try:
        ts = df_full.index[idx]
        s = _to_iso(ts)
        if s:
            return s
    except Exception:
        pass

    for col in ("timestamp", "open_time", "time", "datetime"):
        try:
            if col in df_full.columns:
                s = _to_iso(df_full.iloc[idx][col])
                if s:
                    return s
        except Exception:
            continue
    return None




def _epoch_seconds_from_index_value(x) -> int:
    """Convert a dataframe index value to epoch seconds (int).

    Robust for:
    - pandas.Timestamp / datetime / numpy.datetime64
    - numeric seconds / numeric milliseconds (auto-detected)
    - ISO date strings
    """
    if x is None:
        return 0

    # datetime-like (including numpy.datetime64) / strings
    try:
        ts = pd.to_datetime(x, utc=True, errors="raise")
        # pd.to_datetime on numeric will also succeed, but that's not what we want (it assumes ns)
        # so only accept this branch if x is clearly non-numeric
        if not isinstance(x, (int, float, np.integer, np.floating)):
            return int(ts.timestamp())
    except Exception:
        pass

    # numeric seconds / milliseconds
    try:
        v = float(x)
        # if it's huge, assume ms
        if v > 1e12:
            return int(v / 1000.0)
        return int(v)
    except Exception:
        return 0

def first_hit_walkforward(df_1m_future, side: str, stop: float, take: float):
    """
    Scans future candles in order and returns first hit among SL/TP, else TIME at last close.

    NOTE:
    - df_1m_future MUST start AFTER entry candle (t+1), otherwise you get "instant hit" leaks.
    """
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
    """Detect a CLOSE row even if the writer used a non-standard event label."""
    ev = str(r.get("event") or r.get("type") or "").strip().upper()
    if ev in {"CLOSE", "CLOSED", "EXIT", "SELL", "BUY", "CLOSE_TRADE"}:
        return True
    # Common fields present on a close row
    if r.get("closed_at") is not None:
        return True
    if r.get("exit_price") is not None or r.get("exit") is not None:
        return True
    if r.get("reason") in {"TP", "SL", "TIME"}:
        return True
    return False


def normalize_trades_jsonl(path: str) -> None:
    """Rewrite JSONL so analyzers can reliably pair OPEN/CLOSE.

    Many of our scripts append 2 rows per trade_id but may omit an `event` field
    or use a different label. This function:
      - groups by trade_id
      - picks 1 OPEN and 1 CLOSE row (best-effort)
      - sets event/is_open accordingly
    """

    if not path or not os.path.exists(path):
        return

    # Read all rows
    rows: list[dict] = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                # Skip corrupted lines
                continue

    by_id: dict[str, list[dict]] = {}
    for r in rows:
        tid = str(r.get("trade_id") or r.get("id") or "")
        if not tid:
            continue
        by_id.setdefault(tid, []).append(r)

    normalized: list[dict] = []
    for tid, grp in by_id.items():
        # Prefer obvious close rows
        close_candidates = [g for g in grp if _looks_like_close_row(g)]
        open_candidates = [g for g in grp if g not in close_candidates]

        # If everything looks like close (or open), fall back to opened_at/closed_at sorting
        if not open_candidates and close_candidates:
            # choose earliest as open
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
            # Try to find a second row if exists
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

    # Write atomically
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
    """Rewrite opened_at/closed_at in trades.jsonl using candle-based unix seconds.
    time_map: {trade_id: {"open_ts": int, "close_ts": int}}
    Returns number of rows touched.
    """
    if not time_map:
        return 0

    tmp_path = trades_path + ".tmp"
    touched = 0

    with open(trades_path, "r", encoding="utf-8") as f_in, open(tmp_path, "w", encoding="utf-8") as f_out:
        for line in f_in:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except Exception:
                # keep bad lines as-is
                f_out.write(line + "\n")
                continue

            tid = row.get("trade_id")
            t = time_map.get(str(tid)) if tid is not None else None
            if t:
                open_ts = int(t["open_ts"])
                close_ts = int(t["close_ts"])
                open_iso = ts_to_iso(open_ts)
                close_iso = ts_to_iso(close_ts)

                event = (row.get("event") or row.get("type") or "").upper()
                if not event:
                    # infer event if missing
                    if row.get("is_open") is True:
                        event = "OPEN"
                    elif row.get("is_open") is False:
                        event = "CLOSE"

                if event in ("OPEN", "ENTRY"):
                    row["opened_at"] = open_iso
                    row["opened_at_ts"] = open_ts
                elif event in ("CLOSE", "EXIT"):
                    row["closed_at"] = close_iso
                    row["closed_at_ts"] = close_ts
                else:
                    # if ambiguous, stamp both when fields exist
                    if "opened_at" in row:
                        row["opened_at"] = open_iso
                        row["opened_at_ts"] = open_ts
                    if "closed_at" in row:
                        row["closed_at"] = close_iso
                        row["closed_at_ts"] = close_ts

                touched += 1

            f_out.write(json.dumps(row, ensure_ascii=False) + "\n")

    os.replace(tmp_path, trades_path)
    return touched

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
    ap.add_argument(
        "--no-normalize-trades",
        action="store_true",
        help="Do NOT rewrite trades.jsonl to add/repair event/is_open fields.",
    )
    args = ap.parse_args()

    rng = random.Random(args.seed)

    logger.remove()
    logger.add(args.log_file, rotation="10 MB", level="INFO")

    settings = load_settings()
    notifier = TelegramNotifier(None, None)  # disabled
    client = BinanceClientWrapper(settings)

    store = TradeStoreV2(args.trades_file)
    md = OfflineCSVMarketData("data")

    registry = build_registry_v2()
    exp_store = ExperienceStoreV1(data_dir="data")
    analyzer = PostTradeAnalyzerV1(exp_store)

    selector = StrategySelectorV2(
        min_trades=20, winrate_floor=0.45, explore_rate=0.10, seed=args.seed
    )

    # v8 stack: cooldown first, then risk tuner
    cooldown = PolicyV4Cooldown(
        sl_streak_limit=4,
        cooldown_episodes=5,
        use_tiny_mode=False,  # BLOCK mode (matches your "POLICY BLOCK: cooldown active")
        streak_scope="global",  # keep it simple for walkforward
    )
    risk_tuner = PolicyV2RiskTuner()

    risk_v2 = RiskManagerV2(settings)
    engine = TradeEngineV3(client, risk_v2, store, notifier)

    summary = exp_store.load_summary()

    traded = blocked = no_setup = 0
    wins = losses = 0
    pnl_sum = 0.0

    reason_counter = Counter()
    side_counter = Counter()
    strat_counter = Counter()
    lev_counter = Counter()
    risk_counter = Counter()

    cache = {}

    # Map trade_id -> candle-based open/close timestamps for post-run normalization
    time_map = {}  # str(trade_id) -> {'open_ts': int, 'close_ts': int}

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
        t_max = len(df_full) - args.lookahead - 2  # -2 because we use t+1 start
        if t_max <= t_min:
            no_setup += 1
            continue

        t = rng.randint(t_min, t_max)

        # history up to t (exclusive of entry candle open decision point)
        df_hist_1m = df_full.iloc[:t].copy()

        # IMPORTANT FIX: future starts AFTER entry candle (t+1)
        df_future_1m = df_full.iloc[t + 1 : t + 1 + args.lookahead].copy()
        # HARD BAN: do not allow exits inside the same TF candle as entry.
        # Move future start to the first 1m candle that belongs to the NEXT TF candle.
        entry_tf_open = tf_bucket_open_ts(t, tf_sec)
        j0 = t + 1
        while j0 < len(df_full) and tf_bucket_open_ts(j0, tf_sec) == entry_tf_open:
            j0 += 1
        df_future_1m = df_full.iloc[j0 : j0 + args.lookahead].copy()
        if df_future_1m is None or len(df_future_1m) < 5:
            no_setup += 1
            continue

        df_tf = resample_ohlcv(df_hist_1m, args.tf)
        if len(df_tf) < 60:
            no_setup += 1
            continue

        prefer_side = (
            "SHORT"
            if float(df_tf.iloc[-1]["close"]) < float(df_tf.iloc[-1]["open"])
            else "LONG"
        )

        chosen_strat, pick_info = selector.pick(registry, summary)
        signal = chosen_strat.instance.build_signal_from_candles(
            symbol=sym, df=df_tf, prefer_side=prefer_side
        )

        # --- Cooldown policy ---
        cd = cooldown.decide(signal, summary, ep)

        # If cooldown triggers, persist state in summary (policy_v4 expects these keys)
        if cd.cooldown_until is not None:
            k = cooldown._key(signal)
            summary.setdefault("cooldowns", {})[k] = cd.cooldown_until
            # reset streak when cooldown triggers (prevents "eternal ban")
            summary.setdefault("sl_streaks", {})[k] = 0

        if not cd.allow:
            blocked += 1
            if ep % args.log_every == 0:
                print(f"[{ep}/{args.episodes}] POLICY BLOCK: {cd.reason} (blocked={blocked})")
            continue

        # tiny overrides (if ever enabled)
        if cd.leverage is not None and cd.leverage != signal.leverage:
            signal.leverage = cd.leverage

        # --- Risk tuner ---
        decision = risk_tuner.decide(signal, summary)

        if not decision.allow:
            blocked += 1
            if ep % args.log_every == 0:
                print(f"[{ep}/{args.episodes}] POLICY BLOCK: {decision.reason} (blocked={blocked})")
            continue

        if decision.leverage is not None and decision.leverage != signal.leverage:
            signal.leverage = decision.leverage

        
        # --- Entry sanity / debug placeholder guard ---
        # A few trades previously showed entry_price==50000 (likely a debug/placeholder),
        # and occasional symbol/price mismatch (e.g., DOTUSDT at 50000).
        # We block these to keep walkforward stats honest.
        epx = float(signal.entry_price) if signal.entry_price is not None else None
        if epx is None or not (epx > 0):
            blocked += 1
            if ep % args.log_every == 0:
                print(f"[{ep}/{args.episodes}] BLOCK: bad entry_price={signal.entry_price}")
            continue
        if abs(epx - 50000.0) < 1e-9:
            blocked += 1
            if ep % args.log_every == 0:
                print(f"[{ep}/{args.episodes}] BLOCK: placeholder entry_price=50000 for {signal.symbol}")
            continue
        # If symbol is not BTC, an entry above 10k is almost certainly wrong for our universe.
        if signal.symbol != "BTCUSDT" and epx > 10000:
            blocked += 1
            if ep % args.log_every == 0:
                print(f"[{ep}/{args.episodes}] BLOCK: symbol/price mismatch {signal.symbol} entry={epx}")
            continue

        strat_counter[signal.strategy] += 1
        lev_counter[str(signal.leverage)] += 1
        risk_counter[f"{decision.risk_per_trade:.3f}"] += 1

        balance_usdt = client.get_available_usdt_balance()

        trade = engine.open_trade(
            symbol=signal.symbol,
            side=signal.side,
            strategy=signal.strategy,
            balance_usdt=balance_usdt,
            entry_price=signal.entry_price,
            stop_price=signal.stop_price,
            take_price=signal.take_price,
            leverage=signal.leverage,
            notes=(signal.notes or "")
            + f"\nSelector: {pick_info.reason}\nPolicyV2: {decision.reason} risk={decision.risk_per_trade:.3f}",
            risk_fraction_override=decision.risk_per_trade,
        )
        # Stamp opened_at using 1m candle time (stable, not wallclock)
        try:
            trade.opened_at = ts_to_iso(tf_bucket_close_ts(entry_1m_idx, tf_sec))
        except Exception:
            pass

        # --- Anchor to entry candle open (t) ---
        entry_future = float(df_full.iloc[t]["open"])
        sl_dist = abs(trade.entry_price - trade.stop_price)
        tp_dist = abs(trade.take_price - trade.entry_price)

        trade.entry_price = entry_future
        if trade.side == "LONG":
            trade.stop_price = entry_future - sl_dist
            trade.take_price = entry_future + tp_dist
        else:
            trade.stop_price = entry_future + sl_dist
            trade.take_price = entry_future - tp_dist

        # v8_12: stamp opened_at using *entry TF candle close* time
        open_ts = tf_bucket_close_ts(t, tf_sec)
        trade.opened_at = ts_to_iso(open_ts)

        exit_price, reason, analysis, steps = first_hit_walkforward(
            df_future_1m, side=trade.side, stop=trade.stop_price, take=trade.take_price
        )

        # v8_12: stamp closed_at using the *hit* 1m candle close time.
        # Hard rule: forbid same-candle exit (close_ts must be at least next TF candle).
        if steps > 0 and len(df_future_1m) > 0:
            hit_i = min(steps - 1, len(df_future_1m) - 1)
            exit_1m_idx = future_start_idx + hit_i
            close_ts = tf_bucket_close_ts(exit_1m_idx, tf_sec)
        else:
            close_ts = open_ts

        # Hard prohibition: no exit earlier than open_ts + 60s (next TF candle close)
        min_close = open_ts + tf_sec
        if close_ts < min_close:
            close_ts = min_close

        trade.closed_at = ts_to_iso(close_ts)

        # Store candle-times for later normalization of trades.jsonl
        time_map[str(trade.trade_id)] = {"open_ts": int(open_ts), "close_ts": int(close_ts)}

        analysis = f"{analysis} steps={steps} window={len(df_future_1m)} anchor_entry=t({t}) future_start=t+1({t+1})"

        engine.close_trade(trade, exit_price=exit_price, reason=reason, analysis=analysis)
        # Candle-based time rewrite map (fixes same-timestamp artifacts)
        
        # update recent streak locally
        summary = update_recent(summary, reason)
        recent_local = summary.get("recent", {}) or {}

        # analyzer writes stats; merge recent back in so policy can see it
        summary2 = analyzer.record_closed_trade(
            trade=trade,
            exit_price=exit_price,
            reason=reason,
            analysis=analysis,
            scanner_reason="",
        )
        summary = merge_recent(summary2, recent_local)

        traded += 1
        pnl = float(trade.pnl_usdt or 0.0)
        pnl_sum += pnl

        reason_counter[reason] += 1
        side_counter[trade.side] += 1
        if pnl >= 0:
            wins += 1
        else:
            losses += 1

        if ep % args.log_every == 0:
            wr = (wins / traded) if traded else 0.0
            avg = (pnl_sum / traded) if traded else 0.0
            print(
                f"[{ep}/{args.episodes}] traded={traded} blocked={blocked} no_setup={no_setup} "
                f"winrate={wr:.2%} pnl_avg={avg:.4f}"
            )

    # Optional: normalize the produced trades.jsonl so analyzers can reliably detect CLOSE rows.
    if not args.no_normalize_trades:
        try:
            normalize_trades_jsonl(args.trades_file)
            apply_trade_time_map(args.trades_file, time_map)
        except Exception as e:
            print(f"[warn] normalize_trades_jsonl failed: {e}")

    wr = (wins / traded) if traded else 0.0
    avg = (pnl_sum / traded) if traded else 0.0
    print("\n=== WALKFORWARD DONE (v8_12 hard_no_same_candle_exit) ===")
    print(f"episodes={args.episodes} traded={traded} blocked={blocked} no_setup={no_setup}")
    print(f"winrate={wr:.2%} pnl_sum={pnl_sum:.2f} pnl_avg={avg:.4f}")
    print("Reasons:", dict(reason_counter))
    print("Sides:", dict(side_counter))
    print("Strategy picks:", dict(strat_counter))
    print("Leverage dist:", dict(lev_counter))
    print("Risk dist:", dict(risk_counter))
    print(f"Saved: {args.log_file} + {args.trades_file} + experience files")


if __name__ == "__main__":
    main()