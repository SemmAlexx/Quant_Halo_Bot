import argparse

from loguru import logger

from bot_core.config.settings import load_settings
from bot_core.data.market_data import CandleRequest, OfflineCSVMarketData
from bot_core.data.resample_v2 import resample_ohlcv
from bot_core.data.trade_store import TradeStore
from bot_core.learning.experience_store_v1 import ExperienceStoreV1
from bot_core.learning.policy_v1 import PolicyV1
from bot_core.learning.post_trade_analyzer_v1 import PostTradeAnalyzerV1
from bot_core.market_scanner_v2 import MarketScannerV2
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
    Walk forward candle-by-candle (1m).
    For safety: if both TP and SL are inside one candle → assume worst-case (SL first).
    Returns: (exit_price, reason, analysis, steps)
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
                    "WalkForward: both hit in same candle → worst-case SL first.",
                    steps,
                )
            if hit_sl:
                return stop, "SL", "WalkForward: stop hit.", steps
            if hit_tp:
                return take, "TP", "WalkForward: take hit.", steps

        else:  # SHORT
            hit_sl = high >= stop  # stop above entry for short
            hit_tp = low <= take
            if hit_sl and hit_tp:
                return (
                    stop,
                    "SL",
                    "WalkForward: both hit in same candle → worst-case SL first.",
                    steps,
                )
            if hit_sl:
                return stop, "SL", "WalkForward: stop hit.", steps
            if hit_tp:
                return take, "TP", "WalkForward: take hit.", steps

    # If nothing hit in lookahead window → exit at last close (neutral/mark-to-market)
    last_close = float(df_1m_future.iloc[-1]["close"])
    return (
        last_close,
        "TIME",
        "WalkForward: neither TP nor SL hit within window → exit at last close.",
        steps,
    )


def choose_aligned_signal(
    md, scanner, strat, top_k: int, limit_1m: int, tf: str, train_cut: int
):
    top = scanner.scan(TOP20_USDTM, top_k=top_k)
    if not top:
        return None, None, None

    for candidate in top:
        prefer_side = "SHORT" if "BEAR" in candidate.reason else "LONG"

        df_1m = md.load_ohlcv(
            CandleRequest(symbol=candidate.symbol, timeframe="1m", limit=limit_1m)
        )
        if len(df_1m) <= train_cut + 5:
            continue

        df_1m_train = df_1m.iloc[:train_cut].copy()
        df_15m = resample_ohlcv(df_1m_train, tf)

        signal = strat.build_signal_from_candles(
            symbol=candidate.symbol, df=df_15m, prefer_side=prefer_side
        )
        signal.notes = (
            signal.notes + "\n" if signal.notes else ""
        ) + f"Scanner: {candidate.reason}"

        # Gate: skip conflicts
        if "Align scanner=" in (signal.notes or ""):
            continue

        return candidate, signal, df_1m

    return None, None, None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--episodes", type=int, default=200)
    ap.add_argument("--topk", type=int, default=10)
    ap.add_argument("--limit1m", type=int, default=1500)
    ap.add_argument(
        "--train-cut",
        type=int,
        default=1000,
        help="How many 1m candles used to build signal.",
    )
    ap.add_argument(
        "--lookahead",
        type=int,
        default=300,
        help="How many 1m candles to simulate forward.",
    )
    ap.add_argument("--log-every", type=int, default=25)
    ap.add_argument(
        "--starting-balance",
        type=float,
        default=1000.0,
        help="Offline starting balance used only for risk sizing.",
    )
    args = ap.parse_args()

    logger.remove()
    logger.add("bot_walkforward.log", rotation="10 MB", level="INFO")

    settings = load_settings()

    # offline training: telegram disabled
    notifier = TelegramNotifier(None, None)

    # ✅ OFFLINE client instead of Binance/Bybit
    client = OfflineClient(starting_balance_usdt=args.starting_balance)

    risk = RiskManager(settings)
    store = TradeStore("trades.jsonl")
    engine = TradeEngine(client, risk, store, notifier)

    md = OfflineCSVMarketData("data")
    scanner = MarketScannerV2(md, limit_1m=args.limit1m, tf="15min")
    strat = SimpleTrendStrategyV3()

    exp_store = ExperienceStoreV1(data_dir="data")
    analyzer = PostTradeAnalyzerV1(exp_store)
    policy = PolicyV1()
    summary = exp_store.load_summary()

    total = traded = blocked = no_setup = 0
    wins = losses = 0
    pnl_sum = 0.0

    for ep in range(1, args.episodes + 1):
        total += 1

        chosen, signal, df_1m_full = choose_aligned_signal(
            md,
            scanner,
            strat,
            top_k=args.topk,
            limit_1m=args.limit1m,
            tf="15min",
            train_cut=args.train_cut,
        )
        if not chosen or not signal or df_1m_full is None:
            no_setup += 1
            if ep % args.log_every == 0:
                print(f"[{ep}/{args.episodes}] no aligned setup (no_setup={no_setup})")
            continue

        # Apply policy
        decision = policy.decide(signal, summary)
        if not decision.allow:
            blocked += 1
            if ep % args.log_every == 0:
                print(
                    f"[{ep}/{args.episodes}] POLICY BLOCK: {decision.reason} (blocked={blocked})"
                )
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

        # --- WalkForward FIX v1: anchor entry to future price + sanity ---
        entry_future = float(df_1m_full.iloc[args.train_cut]["open"])

        # Distances from strategy signal (keep same geometry)
        sl_dist = abs(trade.entry_price - trade.stop_price)
        tp_dist = abs(trade.take_price - trade.entry_price)

        # Re-anchor levels around future entry
        trade.entry_price = entry_future
        if trade.side == "LONG":
            trade.stop_price = entry_future - sl_dist
            trade.take_price = entry_future + tp_dist
        else:  # SHORT
            trade.stop_price = entry_future + sl_dist
            trade.take_price = entry_future - tp_dist

        # Sanity gate: levels must be on correct sides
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

        # Walk-forward on FUTURE candles
        start = args.train_cut
        end = min(len(df_1m_full), args.train_cut + args.lookahead)
        df_future = df_1m_full.iloc[start:end].copy()
        if len(df_future) < 5:
            no_setup += 1
            continue

        exit_price, reason, analysis, steps = first_hit_walkforward(
            df_future, side=trade.side, stop=trade.stop_price, take=trade.take_price
        )
        analysis = f"{analysis} steps={steps} window={len(df_future)}"

        engine.close_trade(
            trade, exit_price=exit_price, reason=reason, analysis=analysis
        )

        summary = analyzer.record_closed_trade(
            trade=trade,
            exit_price=exit_price,
            reason=reason,
            analysis=analysis,
            scanner_reason=getattr(chosen, "reason", ""),
        )

        traded += 1
        pnl = float(getattr(trade, "pnl_usdt", 0.0))
        pnl_sum += pnl
        if pnl >= 0:
            wins += 1
        else:
            losses += 1

        if ep % args.log_every == 0:
            wr = (wins / traded) if traded else 0.0
            avg = (pnl_sum / traded) if traded else 0.0
            print(
                f"[{ep}/{args.episodes}] traded={traded} blocked={blocked} no_setup={no_setup} "
                f"winrate={wr:.2%} pnl_sum={pnl_sum:.2f} pnl_avg={avg:.4f}"
            )

    wr = (wins / traded) if traded else 0.0
    avg = (pnl_sum / traded) if traded else 0.0
    print("\n=== WALKFORWARD DONE (v1) ===")
    print(
        f"episodes={args.episodes} traded={traded} blocked={blocked} no_setup={no_setup}"
    )
    print(f"winrate={wr:.2%} pnl_sum={pnl_sum:.2f} pnl_avg={avg:.4f}")
    print("Saved:")
    print(" - data/experience.jsonl")
    print(" - data/experience_summary.json")
    print(" - bot_walkforward.log")


if __name__ == "__main__":
    main()
