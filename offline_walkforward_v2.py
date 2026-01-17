import argparse
import random
from collections import Counter

from loguru import logger

from bot_core.config.settings import load_settings
from bot_core.data.market_data import CandleRequest, OfflineCSVMarketData
from bot_core.data.resample_v2 import resample_ohlcv
from bot_core.data.trade_store import TradeStore
from bot_core.learning.experience_store_v1 import ExperienceStoreV1
from bot_core.learning.policy_v1 import PolicyV1
from bot_core.learning.post_trade_analyzer_v1 import PostTradeAnalyzerV1
from bot_core.notifiers.telegram_notifier import TelegramNotifier
from bot_core.risk.risk_manager import RiskManager
from bot_core.strategies.simple_trend_v3 import SimpleTrendStrategyV3
from bot_core.trade_engine import TradeEngine


# --- OFFLINE CLIENT (no Binance/Bybit dependency) ---
class OfflineClient:
    """
    Minimal client stub for offline training / walkforward.
    TradeEngine checks getattr(client, "available", False) -> should be False.
    """

    available = False

    def __init__(self, starting_balance_usdt: float = 1000.0):
        self._balance = float(starting_balance_usdt)

    def get_available_usdt_balance(self) -> float:
        return float(self._balance)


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
    """
    Candle-by-candle walk-forward (1m).
    If both TP and SL inside one candle → worst-case SL first.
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
        else:  # SHORT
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
    ap.add_argument(
        "--symbol",
        type=str,
        default="",
        help="If set, use only this symbol (e.g. SOLUSDT).",
    )
    ap.add_argument("--limit1m", type=int, default=5000)
    ap.add_argument(
        "--min-history",
        type=int,
        default=1000,
        help="Minimum candles before anchor for signal build.",
    )
    ap.add_argument("--lookahead", type=int, default=300)
    ap.add_argument("--tf", type=str, default="15min")
    ap.add_argument("--log-every", type=int, default=25)
    ap.add_argument(
        "--starting-balance",
        type=float,
        default=1000.0,
        help="Offline starting balance used only for risk sizing.",
    )
    args = ap.parse_args()

    random.seed(args.seed)

    logger.remove()
    logger.add("bot_walkforward_v2.log", rotation="10 MB", level="INFO")

    settings = load_settings()

    notifier = TelegramNotifier(None, None)  # disable telegram for training

    # ✅ OFFLINE client instead of Binance/Bybit
    client = OfflineClient(starting_balance_usdt=args.starting_balance)

    risk = RiskManager(settings)
    store = TradeStore("trades.jsonl")
    engine = TradeEngine(client, risk, store, notifier)

    md = OfflineCSVMarketData("data")
    strat = SimpleTrendStrategyV3()

    exp_store = ExperienceStoreV1(data_dir="data")
    analyzer = PostTradeAnalyzerV1(exp_store)
    policy = PolicyV1()
    summary = exp_store.load_summary()

    total = traded = blocked = no_setup = 0
    wins = losses = 0
    pnl_sum = 0.0

    reason_counter = Counter()
    side_counter = Counter()

    symbols = [args.symbol] if args.symbol else TOP20_USDTM

    # Cache CSV in memory to speed up
    cache = {}

    for ep in range(1, args.episodes + 1):
        total += 1

        sym = random.choice(symbols)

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

        # Pick random anchor t (so every episode uses a different time slice)
        t_min = args.min_history
        t_max = len(df_full) - args.lookahead - 1
        if t_max <= t_min:
            no_setup += 1
            continue

        t = random.randint(t_min, t_max)

        df_hist_1m = df_full.iloc[:t].copy()
        df_future_1m = df_full.iloc[t : t + args.lookahead].copy()

        # Build signal on history only
        df_tf = resample_ohlcv(df_hist_1m, args.tf)
        if len(df_tf) < 60:
            no_setup += 1
            continue

        # prefer_side heuristic from last trend in history (simple)
        prefer_side = "LONG"
        try:
            # if last close < last open on tf → bearish bias
            if float(df_tf.iloc[-1]["close"]) < float(df_tf.iloc[-1]["open"]):
                prefer_side = "SHORT"
        except Exception:
            pass

        signal = strat.build_signal_from_candles(
            symbol=sym, df=df_tf, prefer_side=prefer_side
        )

        decision = policy.decide(signal, summary)
        if not decision.allow:
            blocked += 1
            continue
        if decision.leverage != signal.leverage:
            signal.leverage = decision.leverage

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
            notes=signal.notes,
        )

        # Anchor entry to future open at t, keep SL/TP geometry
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

        # Sanity
        if trade.side == "LONG" and not (
            trade.stop_price < trade.entry_price < trade.take_price
        ):
            no_setup += 1
            continue
        if trade.side == "SHORT" and not (
            trade.take_price < trade.entry_price < trade.stop_price
        ):
            no_setup += 1
            continue

        exit_price, reason, analysis, steps = first_hit_walkforward(
            df_future_1m, side=trade.side, stop=trade.stop_price, take=trade.take_price
        )
        analysis = f"{analysis} steps={steps} window={len(df_future_1m)} anchor={t}"

        engine.close_trade(
            trade, exit_price=exit_price, reason=reason, analysis=analysis
        )

        summary = analyzer.record_closed_trade(
            trade=trade,
            exit_price=exit_price,
            reason=reason,
            analysis=analysis,
            scanner_reason="",  # v2 doesn’t rely on scanner yet
        )

        traded += 1
        pnl = float(getattr(trade, "pnl_usdt", 0.0))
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
                f"winrate={wr:.2%} pnl_sum={pnl_sum:.2f} pnl_avg={avg:.4f} "
                f"reasons={dict(reason_counter)} sides={dict(side_counter)}"
            )

    wr = (wins / traded) if traded else 0.0
    avg = (pnl_sum / traded) if traded else 0.0
    print("\n=== WALKFORWARD DONE (v2) ===")
    print(
        f"episodes={args.episodes} traded={traded} blocked={blocked} no_setup={no_setup}"
    )
    print(f"winrate={wr:.2%} pnl_sum={pnl_sum:.2f} pnl_avg={avg:.4f}")
    print("Reasons:", dict(reason_counter))
    print("Sides:", dict(side_counter))
    print("Saved: bot_walkforward_v2.log + trades.jsonl + experience files")


if __name__ == "__main__":
    main()
