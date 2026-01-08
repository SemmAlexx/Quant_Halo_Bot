import random
<<<<<<< HEAD
import sys
import argparse
from dataclasses import dataclass
=======

>>>>>>> 8f474f0 (D1 stable: dom-thr=0.65 dom-pen=30 explore=0.10)
from loguru import logger

from bot_core.config.settings import load_settings
from bot_core.data.market_data import CandleRequest, OfflineCSVMarketData
from bot_core.data.resample_v2 import resample_ohlcv
from bot_core.data.trade_store import TradeStore
<<<<<<< HEAD
=======
from bot_core.exchange.binance_client import BinanceClientWrapper
>>>>>>> 8f474f0 (D1 stable: dom-thr=0.65 dom-pen=30 explore=0.10)
from bot_core.learning.experience_store_v1 import ExperienceStoreV1
from bot_core.learning.policy_v1 import PolicyV1
from bot_core.learning.post_trade_analyzer_v1 import PostTradeAnalyzerV1
from bot_core.market_scanner_v2 import MarketScannerV2
from bot_core.notifiers.telegram_notifier import TelegramNotifier
from bot_core.risk.risk_manager import RiskManager
from bot_core.strategies.simple_trend_v3 import SimpleTrendStrategyV3
from bot_core.trade_engine import TradeEngine
<<<<<<< HEAD

=======
>>>>>>> 8f474f0 (D1 stable: dom-thr=0.65 dom-pen=30 explore=0.10)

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


@dataclass
class PaperClient:
    """Мінімальний клієнт, щоб TradeEngine/RiskManager могли працювати без Binance."""

    balance_usdt: float = 1000.0
    available: bool = False

    def get_available_usdt_balance(self) -> float:
        return float(self.balance_usdt)


def split_history_future(df, min_hist: int = 200, horizon: int = 48):
    """
    Розділяє df на (історія, майбутнє) так, щоб:
    - сигнал будувався лише на історії
    - результат визначався тільки по future
    horizon=48 => 12 годин на 15m
    """
    n = len(df)
    if n < (min_hist + horizon + 10):
        return None, None
    i = random.randint(min_hist, n - horizon - 1)
    return df.iloc[:i].copy(), df.iloc[i : i + horizon].copy()


def simulate_outcome(signal, df_future):
    """
    Консервативна симуляція:
    - LONG: TP якщо high>=take, SL якщо low<=stop
    - SHORT: TP якщо low<=take, SL якщо high>=stop
    - якщо в одній свічці і SL і TP => SL (гірший варіант)
    - якщо нічого не сталося до кінця => TIME (exit по close останньої свічки)
    """
    side = str(signal.side).upper()
    stop = float(signal.stop_price)
    take = float(signal.take_price)

    for _, row in df_future.iterrows():
        hi = float(row["high"])
        lo = float(row["low"])

        if side == "LONG":
            hit_sl = lo <= stop
            hit_tp = hi >= take
            if hit_sl and hit_tp:
                return stop, "SL", "Both TP/SL in same candle → conservative SL"
            if hit_sl:
                return stop, "SL", "Stop-loss hit in paper sim"
            if hit_tp:
                return take, "TP", "Take-profit hit in paper sim"
        else:  # SHORT
            hit_sl = hi >= stop
            hit_tp = lo <= take
            if hit_sl and hit_tp:
                return stop, "SL", "Both TP/SL in same candle → conservative SL"
            if hit_sl:
                return stop, "SL", "Stop-loss hit in paper sim"
            if hit_tp:
                return take, "TP", "Take-profit hit in paper sim"

    last_close = float(df_future.iloc[-1]["close"])
    return last_close, "TIME", "Timeout exit in paper sim"


def main(
    paper: bool = False,
    horizon: int = 48,
    min_hist: int = 200,
    trades_file: str = "trades.jsonl",
    top_k: int = 10,
    shuffle_top: bool = False,
    seed: int | None = None,
) -> int:
    # ✅ для відтворюваних батчів/тестів
    if seed is not None:
        random.seed(seed)

    settings = load_settings()

<<<<<<< HEAD
    # У paper/offline режимі ключі не потрібні
    if (not paper) and (
        not settings.binance.api_key or not settings.binance.api_secret
    ):
=======
    if not settings.binance.api_key or not settings.binance.api_secret:
>>>>>>> 8f474f0 (D1 stable: dom-thr=0.65 dom-pen=30 explore=0.10)
        logger.error(
            "BINANCE_API_KEY / BINANCE_API_SECRET не задані в змінних середовища"
        )
        print("Помилка: спочатку задай BINANCE_API_KEY та BINANCE_API_SECRET")
        return 1

    # --- client selection ---
    if paper:
        client = PaperClient(balance_usdt=1000.0)
        print("🧾 PAPER режим: Binance НЕ використовується. Беремо дані з CSV.")
    else:
        from bot_core.exchange.binance_client import BinanceClientWrapper  # lazy import

        client = BinanceClientWrapper(settings)

    risk = RiskManager(settings)
    store = TradeStore(trades_file)
    notifier = TelegramNotifier(settings.telegram.bot_token, settings.telegram.chat_id)
    engine = TradeEngine(client, risk, store, notifier)

    exp_store = ExperienceStoreV1(data_dir="data")
    analyzer = PostTradeAnalyzerV1(exp_store)
    policy = PolicyV1()
    summary = exp_store.load_summary()

<<<<<<< HEAD
    if not getattr(client, "available", False):
        print("⚠️ OFFLINE режим: свічки беремо з CSV.")
=======
    if not client.available:
        print("⚠️ OFFLINE режим: Binance недоступний. Беремо свічки з CSV.")
>>>>>>> 8f474f0 (D1 stable: dom-thr=0.65 dom-pen=30 explore=0.10)

    balance_usdt = client.get_available_usdt_balance()
    print("Available USDT balance:", balance_usdt)

    md = OfflineCSVMarketData("data")
    scanner = MarketScannerV2(md, limit_1m=1200, tf="15min")

<<<<<<< HEAD
    top = scanner.scan(TOP20_USDTM, top_k=top_k)
=======
    top = scanner.scan(TOP20_USDTM, top_k=10)
>>>>>>> 8f474f0 (D1 stable: dom-thr=0.65 dom-pen=30 explore=0.10)
    if not top:
        print("❌ Scanner found 0 symbols (no CSV data). Add CSVs to ./data first.")
        return 0

    # ✅ анти-залипання: перемішуємо топ, щоб не брати завжди №1
    if shuffle_top:
        random.shuffle(top)

    print("\n=== SCAN TOP ===")
    for r in top[: min(10, len(top))]:
        print(f"{r.symbol}: {r.score:.1f} | {r.reason}")

<<<<<<< HEAD
    chosen = None
    chosen_signal = None
    chosen_future = None
=======
        chosen = None
    chosen_signal = None
>>>>>>> 8f474f0 (D1 stable: dom-thr=0.65 dom-pen=30 explore=0.10)

    strat = SimpleTrendStrategyV3()

    for candidate in top:
        prefer_side = "SHORT" if "BEAR" in candidate.reason else "LONG"
<<<<<<< HEAD
=======

        df_1m = md.load_ohlcv(
            CandleRequest(symbol=candidate.symbol, timeframe="1m", limit=1200)
        )
        df = resample_ohlcv(df_1m, "15min")

        signal = strat.build_signal_from_candles(
            symbol=candidate.symbol, df=df, prefer_side=prefer_side
        )

        signal.notes = (
            signal.notes + "\n" if signal.notes else ""
        ) + f"Scanner: {candidate.reason}"

        # GATE v1: skip if conflict
        if "Align scanner=" in signal.notes:
            print(f"⛔ Gate: conflict on {candidate.symbol} → skip")
            continue

        chosen = candidate
        chosen_signal = signal
        break

    if not chosen:
        print("⛔ Gate: no aligned setup in TOP list → SKIP cycle.")
        return

    best = chosen
    signal = chosen_signal

    print(f"\n✅ Selected (aligned): {best.symbol} (score={best.score:.1f})")
>>>>>>> 8f474f0 (D1 stable: dom-thr=0.65 dom-pen=30 explore=0.10)

        df_1m = md.load_ohlcv(
            CandleRequest(symbol=candidate.symbol, timeframe="1m", limit=1200)
        )
        df = resample_ohlcv(df_1m, "15min")

        df_hist, df_future = split_history_future(
            df, min_hist=min_hist, horizon=horizon
        )
        if df_hist is None:
            print(f"⛔ Not enough candles for paper sim on {candidate.symbol} → skip")
            continue

        signal = strat.build_signal_from_candles(
            symbol=candidate.symbol, df=df_hist, prefer_side=prefer_side
        )

        signal.notes = (
            signal.notes + "\n" if signal.notes else ""
        ) + f"Scanner: {candidate.reason}"

        # GATE v1: skip if conflict
        if "Align scanner=" in signal.notes:
            print(f"⛔ Gate: conflict on {candidate.symbol} → skip")
            continue

        chosen = candidate
        chosen_signal = signal
        chosen_future = df_future
        break

    if not chosen:
        print("⛔ Gate: no aligned setup in TOP list → SKIP cycle.")
        return 0

    best = chosen
    signal = chosen_signal

    print(f"\n✅ Selected (aligned): {best.symbol} (score={best.score:.1f})")
    print(f"\nSignal: {signal.strategy} | {signal.symbol} | {signal.side}")
    print(
<<<<<<< HEAD
        f"Entry={signal.entry_price:.6f}, Stop={signal.stop_price:.6f}, "
        f"Take={signal.take_price:.6f}, Lev={signal.leverage}"
=======
        f"Entry={signal.entry_price:.6f}, Stop={signal.stop_price:.6f}, Take={signal.take_price:.6f}, Lev={signal.leverage}"
>>>>>>> 8f474f0 (D1 stable: dom-thr=0.65 dom-pen=30 explore=0.10)
    )
    print("Notes:", signal.notes)

    decision = policy.decide(signal, summary)
    if not decision.allow:
        print(f"⛔ Policy block: {decision.reason}")
<<<<<<< HEAD
        return 0
=======
        return
>>>>>>> 8f474f0 (D1 stable: dom-thr=0.65 dom-pen=30 explore=0.10)
    if decision.leverage != signal.leverage:
        print(f"⚙️ Policy: {decision.reason}")
        signal.leverage = decision.leverage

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

    # ✅ Deterministic paper sim from future candles
    exit_price, reason, analysis = simulate_outcome(signal, chosen_future)
    engine.close_trade(trade, exit_price=exit_price, reason=reason, analysis=analysis)

    summary = analyzer.record_closed_trade(
        trade=trade,
        exit_price=exit_price,
        reason=reason,
        analysis=analysis,
        scanner_reason=best.reason,
    )

    print(
        "🧠 Learning saved | strategy stats:",
        summary.get("by_strategy", {}).get(signal.strategy, {}),
    )

<<<<<<< HEAD
    print("\n✅ Done. Check trades file and Telegram (if enabled).")
    print(f"🧾 Trades file: {trades_file}")
    return 0


def cli_main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--paper", action="store_true", help="Run in paper/offline mode")
    p.add_argument("--log-file", default="bot.log")

    p.add_argument(
        "--horizon",
        type=int,
        default=48,
        help="15m candles forward to simulate (48=12h)",
    )
    p.add_argument(
        "--min-hist",
        type=int,
        default=200,
        help="min 15m candles for history before entry",
    )

    p.add_argument(
        "--trades-file", default="trades.jsonl", help="Where to append trades (.jsonl)"
    )
    p.add_argument(
        "--top-k", type=int, default=10, help="How many symbols to take from scanner"
    )
    p.add_argument(
        "--shuffle-top",
        action="store_true",
        help="Shuffle top list to avoid symbol bias",
    )
    p.add_argument(
        "--seed", type=int, default=None, help="Random seed for reproducible runs"
    )

    args, unknown = p.parse_known_args()

    logger.remove()
    logger.add(sys.stderr, level="INFO")
    logger.add(args.log_file, rotation="10 MB", level="INFO")

    logger.info(
        f"START run_bot.py paper={args.paper} unknown={unknown} log_file={args.log_file} "
        f"horizon={args.horizon} min_hist={args.min_hist} trades_file={args.trades_file} "
        f"top_k={args.top_k} shuffle_top={args.shuffle_top} seed={args.seed}"
    )

    return main(
        paper=args.paper,
        horizon=args.horizon,
        min_hist=args.min_hist,
        trades_file=args.trades_file,
        top_k=args.top_k,
        shuffle_top=args.shuffle_top,
        seed=args.seed,
    )


if __name__ == "__main__":
    raise SystemExit(cli_main())
=======
    print("\n✅ Done. Check trades.jsonl and Telegram (if enabled).")

    if __name__ == "__main__":
        main()
>>>>>>> 8f474f0 (D1 stable: dom-thr=0.65 dom-pen=30 explore=0.10)
