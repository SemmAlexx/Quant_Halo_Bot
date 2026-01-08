import random

from loguru import logger

from bot_core.config.settings import load_settings
from bot_core.data.market_data import CandleRequest, OfflineCSVMarketData
from bot_core.data.resample_v2 import resample_ohlcv
from bot_core.data.trade_store import TradeStore
from bot_core.exchange.binance_client import BinanceClientWrapper
from bot_core.learning.experience_store_v1 import ExperienceStoreV1
from bot_core.learning.policy_v1 import PolicyV1
from bot_core.learning.post_trade_analyzer_v1 import PostTradeAnalyzerV1
from bot_core.market_scanner_v2 import MarketScannerV2
from bot_core.notifiers.telegram_notifier import TelegramNotifier
from bot_core.risk.risk_manager import RiskManager
from bot_core.strategies.simple_trend_v3 import SimpleTrendStrategyV3
from bot_core.trade_engine import TradeEngine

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


def main():
    logger.add("bot.log", rotation="10 MB")
    settings = load_settings()

    if not settings.binance.api_key or not settings.binance.api_secret:
        logger.error(
            "BINANCE_API_KEY / BINANCE_API_SECRET не задані в змінних середовища"
        )
        print("Помилка: спочатку задай BINANCE_API_KEY та BINANCE_API_SECRET")
        return

    client = BinanceClientWrapper(settings)
    risk = RiskManager(settings)
    store = TradeStore("trades.jsonl")
    notifier = TelegramNotifier(settings.telegram.bot_token, settings.telegram.chat_id)
    engine = TradeEngine(client, risk, store, notifier)

    exp_store = ExperienceStoreV1(data_dir="data")
    analyzer = PostTradeAnalyzerV1(exp_store)
    policy = PolicyV1()
    summary = exp_store.load_summary()

    if not client.available:
        print("⚠️ OFFLINE режим: Binance недоступний. Беремо свічки з CSV.")

    balance_usdt = client.get_available_usdt_balance()
    print("Available USDT balance:", balance_usdt)

    md = OfflineCSVMarketData("data")
    scanner = MarketScannerV2(md, limit_1m=1200, tf="15min")

    top = scanner.scan(TOP20_USDTM, top_k=10)
    if not top:
        print("❌ Scanner found 0 symbols (no CSV data). Add CSVs to ./data first.")
        return

    print("\n=== SCAN TOP-3 ===")
    for r in top:
        print(f"{r.symbol}: {r.score:.1f} | {r.reason}")

        chosen = None
    chosen_signal = None

    strat = SimpleTrendStrategyV3()

    for candidate in top:
        prefer_side = "SHORT" if "BEAR" in candidate.reason else "LONG"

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

    print(f"\nSignal: {signal.strategy} | {signal.symbol} | {signal.side}")
    print(
        f"Entry={signal.entry_price:.6f}, Stop={signal.stop_price:.6f}, Take={signal.take_price:.6f}, Lev={signal.leverage}"
    )
    print("Notes:", signal.notes)

    decision = policy.decide(signal, summary)
    if not decision.allow:
        print(f"⛔ Policy block: {decision.reason}")
        return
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

    # Simulation outcome (temporary)
    if random.random() < 0.6:
        exit_price = trade.take_price
        reason = "TP"
        analysis = "Take-profit reached in simulation."
    else:
        exit_price = trade.stop_price
        reason = "SL"
        analysis = "Stop-loss hit in simulation."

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

    print("\n✅ Done. Check trades.jsonl and Telegram (if enabled).")

    if __name__ == "__main__":
        main()
