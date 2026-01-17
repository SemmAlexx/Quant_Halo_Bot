import argparse
import random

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
    Minimal client stub for offline training.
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


def choose_aligned_signal(
    md: OfflineCSVMarketData,
    scanner: MarketScannerV2,
    strat: SimpleTrendStrategyV3,
    top_k: int,
):
    top = scanner.scan(TOP20_USDTM, top_k=top_k)
    if not top:
        return None, None, None

    for candidate in top:
        prefer_side = "SHORT" if "BEAR" in candidate.reason else "LONG"

        df_1m = md.load_ohlcv(
            CandleRequest(
                symbol=candidate.symbol, timeframe="1m", limit=scanner.limit_1m
            )
        )
        df = resample_ohlcv(df_1m, scanner.tf)

        signal = strat.build_signal_from_candles(
            symbol=candidate.symbol, df=df, prefer_side=prefer_side
        )
        signal.notes = (
            signal.notes + "\n" if signal.notes else ""
        ) + f"Scanner: {candidate.reason}"

        # Gate v1: skip conflicts
        if "Align scanner=" in (signal.notes or ""):
            continue

        return candidate, signal, top

    return None, None, top


def prob_tp_from_score(signal_notes: str, base: float, score_boost: float):
    """
    Very simple training simulator:
    - base TP probability
    - small boost if scanner score is high (if present in notes)
    This is NOT market-realistic, but helps quickly build policy behavior in v1.
    """
    p = base
    if signal_notes:
        # Try to parse "... Score=56.4" if present in notes
        import re

        m = re.search(r"Score=([0-9\.]+)", signal_notes)
        if m:
            try:
                sc = float(m.group(1))
                # map score roughly 0..100 → add up to score_boost
                p += max(0.0, min(score_boost, (sc / 100.0) * score_boost))
            except Exception:
                pass
    # clamp
    if p < 0.05:
        p = 0.05
    if p > 0.90:
        p = 0.90
    return p


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--episodes", type=int, default=200)
    ap.add_argument("--topk", type=int, default=10)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument(
        "--base-tp",
        type=float,
        default=0.55,
        help="Base probability of TP in simulator (v1).",
    )
    ap.add_argument(
        "--score-boost",
        type=float,
        default=0.10,
        help="Extra TP probability from high score (v1).",
    )
    ap.add_argument("--log-every", type=int, default=25)
    ap.add_argument(
        "--starting-balance",
        type=float,
        default=1000.0,
        help="Offline starting balance used only for risk sizing.",
    )
    args = ap.parse_args()

    random.seed(args.seed)

    # Keep logs clean for training
    logger.remove()
    logger.add("bot_train.log", rotation="10 MB", level="INFO")

    settings = load_settings()

    # We are offline-training: Telegram must be disabled
    notifier = TelegramNotifier(None, None)

    # ✅ OFFLINE client instead of Binance/Bybit
    client = OfflineClient(starting_balance_usdt=args.starting_balance)

    risk = RiskManager(settings)
    store = TradeStore("trades.jsonl")
    engine = TradeEngine(client, risk, store, notifier)

    md = OfflineCSVMarketData("data")
    scanner = MarketScannerV2(md, limit_1m=1200, tf="15min")
    strat = SimpleTrendStrategyV3()

    exp_store = ExperienceStoreV1(data_dir="data")
    analyzer = PostTradeAnalyzerV1(exp_store)
    policy = PolicyV1()

    summary = exp_store.load_summary()

    total = 0
    traded = 0
    blocked = 0
    no_setup = 0

    wins = 0
    losses = 0
    pnl_sum = 0.0

    for ep in range(1, args.episodes + 1):
        total += 1

        chosen, signal, top = choose_aligned_signal(md, scanner, strat, top_k=args.topk)
        if not chosen or not signal:
            no_setup += 1
            if ep % args.log_every == 0:
                print(f"[{ep}/{args.episodes}] no aligned setup (no_setup={no_setup})")
            continue

        # Apply policy BEFORE trade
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

        # Balance (offline client returns fixed)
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

        # Simulate outcome (v1)
        p_tp = prob_tp_from_score(
            signal.notes or "", base=args.base_tp, score_boost=args.score_boost
        )
        if random.random() < p_tp:
            exit_price = trade.take_price
            reason = "TP"
            analysis = "Offline train v1: TP in simulator."
        else:
            exit_price = trade.stop_price
            reason = "SL"
            analysis = "Offline train v1: SL in simulator."

        engine.close_trade(
            trade, exit_price=exit_price, reason=reason, analysis=analysis
        )

        # Learning write-back
        summary = analyzer.record_closed_trade(
            trade=trade,
            exit_price=exit_price,
            reason=reason,
            analysis=analysis,
            scanner_reason=getattr(chosen, "reason", ""),
        )

        traded += 1
        pnl_sum += float(getattr(trade, "pnl_usdt", 0.0))
        if float(getattr(trade, "pnl_usdt", 0.0)) >= 0:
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
    print("\n=== TRAIN DONE (v1) ===")
    print(
        f"episodes={args.episodes} traded={traded} blocked={blocked} no_setup={no_setup}"
    )
    print(f"winrate={wr:.2%} pnl_sum={pnl_sum:.2f} pnl_avg={avg:.4f}")
    print("Saved:")
    print(" - data/experience.jsonl")
    print(" - data/experience_summary.json")
    print(" - bot_train.log")


if __name__ == "__main__":
    main()
