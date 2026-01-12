#!/usr/bin/env python3
"""
offline_walkforward_v8_5.py
- Fixes "instant TP/SL" leak by starting future window at t+1 (entry candle excluded).
- Fixes "instant_close_<=1s" artifact by stamping opened_at/closed_at from candle time (not wall-clock).
- Keeps v8 behavior: cooldown policy (PolicyV4Cooldown) + risk tuner (PolicyV2RiskTuner).

Usage:
  python offline_walkforward_v8_5.py --episodes 200 --seed 42
"""

import argparse
import random
from collections import Counter
from datetime import datetime, timezone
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
            trade.opened_at = ts_to_iso(int(df_1m_full.index[entry_1m_idx]))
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

        # --- FIX: stamp opened_at using candle time (not wall-clock) ---
        ot = _candle_time(df_full, t)
        if ot:
            trade.opened_at = ot

        exit_price, reason, analysis, steps = first_hit_walkforward(
            df_future_1m, side=trade.side, stop=trade.stop_price, take=trade.take_price
        )

        # --- FIX: stamp closed_at using the *hit* 1m candle time (not episode idx) ---
        ct = None
        if steps and len(df_future_1m) >= steps:
            try:
                ct = ts_to_iso(int(df_future_1m.index[steps-1]))
            except Exception:
                ct = None
        if ct:
            trade.closed_at = ct

        analysis = f"{analysis} steps={steps} window={len(df_future_1m)} anchor_entry=t({t}) future_start=t+1({t+1})"

        engine.close_trade(trade, exit_price=exit_price, reason=reason, analysis=analysis)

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

    wr = (wins / traded) if traded else 0.0
    avg = (pnl_sum / traded) if traded else 0.0
    print("\n=== WALKFORWARD DONE (v8_3 close_time_fix) ===")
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
