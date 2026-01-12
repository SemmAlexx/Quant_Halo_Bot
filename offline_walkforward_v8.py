import argparse
import random
from collections import Counter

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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--episodes", type=int, default=200)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--limit1m", type=int, default=1200)
    ap.add_argument("--min-history", type=int, default=960)
    ap.add_argument("--lookahead", type=int, default=200)
    ap.add_argument("--tf", type=str, default="15min")
    ap.add_argument("--log-every", type=int, default=25)
    args = ap.parse_args()

    rng = random.Random(args.seed)

    logger.remove()
    logger.add("bot_walkforward_v8.log", rotation="10 MB", level="INFO")

    settings = load_settings()
    notifier = TelegramNotifier(None, None)  # disabled
    client = BinanceClientWrapper(settings)

    store = TradeStoreV2("trades.jsonl")
    md = OfflineCSVMarketData("data")

    registry = build_registry_v2()
    exp_store = ExperienceStoreV1(data_dir="data")
    analyzer = PostTradeAnalyzerV1(exp_store)

    selector = StrategySelectorV2(
        min_trades=20, winrate_floor=0.45, explore_rate=0.10, seed=args.seed
    )
    policy = PolicyV2RiskTuner()

    # Cooldown: matches your log pattern (SL streak=4 -> cooldown 5)
    cooldown = PolicyV4Cooldown(
        sl_streak_limit=4,
        cooldown_episodes=5,
        tiny_risk=0.006,
        tiny_leverage=1,
        use_tiny_mode=False,  # BLOCK mode (matches your printed "POLICY BLOCK: cooldown active")
        streak_scope="strategy",
    )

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
        t_max = len(df_full) - args.lookahead - 1
        if t_max <= t_min:
            no_setup += 1
            continue

        t = rng.randint(t_min, t_max)
        df_hist_1m = df_full.iloc[:t].copy()
        df_future_1m = df_full.iloc[t : t + args.lookahead].copy()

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

        # ---- Policy stack: Cooldown -> RiskTuner ----
        cd = cooldown.decide(signal, summary, ep)

        # If cooldown triggers a window, persist it and reset streak to avoid infinite re-trigger
        if cd.cooldown_until is not None:
            k_cd = cooldown._key(signal)
            summary.setdefault("cooldowns", {})[k_cd] = cd.cooldown_until
            summary.setdefault("sl_streaks", {})[k_cd] = 0

        # If cooldown blocks, respect it
        if not cd.allow:
            blocked += 1
            if ep % args.log_every == 0:
                print(
                    f"[{ep}/{args.episodes}] POLICY BLOCK: {cd.reason} (blocked={blocked})"
                )
            continue

        # Apply tiny overrides (only relevant if use_tiny_mode=True)
        if cd.leverage is not None and cd.leverage != signal.leverage:
            signal.leverage = cd.leverage

        decision = policy.decide(signal, summary)

        if not decision.allow:
            blocked += 1
            if ep % args.log_every == 0:
                print(
                    f"[{ep}/{args.episodes}] POLICY BLOCK: {decision.reason} (blocked={blocked})"
                )
            continue

        if decision.leverage is not None and decision.leverage != signal.leverage:
            signal.leverage = decision.leverage

        # Risk override (risk-tuner is primary; cooldown tiny-mode can override if enabled)
        risk_override = decision.risk_per_trade
        if cd.risk_per_trade is not None:
            risk_override = cd.risk_per_trade

        strat_counter[signal.strategy] += 1
        lev_counter[str(signal.leverage)] += 1
        risk_counter[f"{risk_override:.3f}"] += 1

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
            + f"\nSelector: {pick_info.reason}\nPolicyV2: {decision.reason} risk={risk_override:.3f}",
            risk_fraction_override=risk_override,
        )

        # anchor to future open (simulated entry)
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

        exit_price, reason, analysis, steps = first_hit_walkforward(
            df_future_1m, side=trade.side, stop=trade.stop_price, take=trade.take_price
        )
        analysis = f"{analysis} steps={steps} window={len(df_future_1m)} anchor={t}"

        engine.close_trade(
            trade, exit_price=exit_price, reason=reason, analysis=analysis
        )

        # ---- Update cooldown streaks (per scope key) ----
        k_cd = cooldown._key(signal)
        summary.setdefault("sl_streaks", {})
        if reason == "SL":
            summary["sl_streaks"][k_cd] = (
                int(summary["sl_streaks"].get(k_cd, 0) or 0) + 1
            )
        else:
            summary["sl_streaks"][k_cd] = 0

        # update old recent streak locally (kept for compatibility with other components)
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
    print("\n=== WALKFORWARD DONE (v8 cooldown+risk_tuner) ===")
    print(
        f"episodes={args.episodes} traded={traded} blocked={blocked} no_setup={no_setup}"
    )
    print(f"winrate={wr:.2%} pnl_sum={pnl_sum:.2f} pnl_avg={avg:.4f}")
    print("Reasons:", dict(reason_counter))
    print("Sides:", dict(side_counter))
    print("Strategy picks:", dict(strat_counter))
    print("Leverage dist:", dict(lev_counter))
    print("Risk dist:", dict(risk_counter))
    print("Saved: bot_walkforward_v8.log + trades.jsonl + experience files")


if __name__ == "__main__":
    main()
