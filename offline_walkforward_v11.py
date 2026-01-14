import argparse
import os
import sys
import json
import time
import random
import statistics as st
from dataclasses import dataclass
from collections import Counter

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
    balance_usdt: float = 1000.0
    available: bool = False

    def get_available_usdt_balance(self) -> float:
        return float(self.balance_usdt)


def _extract_rsi_from_notes(notes: str) -> float | None:
    """
    Працює з нотатками SimpleTrendStrategyV3 типу:
      - "... RSI=70.1 → cautious LONG ..."
      - "... RSI=61.5 → LONG ..."
    """
    if not notes:
        return None
    import re

    m = re.search(r"RSI=([-0-9.]+)", notes)
    if not m:
        return None
    try:
        return float(m.group(1))
    except Exception:
        return None


def gate_v12_light(signal, gate_rsi_hot_long: float, gate_rsi_cold_short: float):
    """
    Легка (v12) відсічка "перегрітих" weak/cautious сигналів по RSI.
    Повертає (allow: bool, reason: str)
    """
    notes = signal.notes or ""
    rsi = _extract_rsi_from_notes(notes)
    side = str(signal.side).upper()

    is_weak = ("Weak trend" in notes) or ("cautious" in notes.lower())
    if not is_weak or rsi is None:
        return True, "Gate v12: pass"

    if side == "LONG" and rsi >= gate_rsi_hot_long:
        return False, f"Gate v12: skip (weak LONG RSI={rsi:.1f} >= {gate_rsi_hot_long})"
    if side == "SHORT" and rsi <= gate_rsi_cold_short:
        return (
            False,
            f"Gate v12: skip (weak SHORT RSI={rsi:.1f} <= {gate_rsi_cold_short})",
        )

    return True, "Gate v12: pass"


def simulate_outcome_with_bars(signal, df_future):
    """
    Повертає: (exit_price, reason, analysis, bars_used)
    bars_used = скільки 15m барів реально "пройшло" до виходу (1..horizon), або horizon якщо TIME.
    Консервативно: якщо TP і SL в одному барі -> SL.
    TIME: v10 conservative (LONG -> min(open,close), SHORT -> max(open,close)) останнього бару.
    """
    side = str(signal.side).upper()
    stop = float(signal.stop_price)
    take = float(signal.take_price)

    bars = 0
    max_hi = -1e18
    min_lo = 1e18

    for _, row in df_future.iterrows():
        bars += 1
        hi = float(row["high"])
        lo = float(row["low"])
        max_hi = max(max_hi, hi)
        min_lo = min(min_lo, lo)

        if side == "LONG":
            hit_sl = lo <= stop
            hit_tp = hi >= take
            if hit_sl and hit_tp:
                return stop, "SL", "Both TP/SL in same candle → conservative SL", bars
            if hit_sl:
                return stop, "SL", "Stop-loss hit in paper sim", bars
            if hit_tp:
                return take, "TP", "Take-profit hit in paper sim", bars
        else:
            hit_sl = hi >= stop
            hit_tp = lo <= take
            if hit_sl and hit_tp:
                return stop, "SL", "Both TP/SL in same candle → conservative SL", bars
            if hit_sl:
                return stop, "SL", "Stop-loss hit in paper sim", bars
            if hit_tp:
                return take, "TP", "Take-profit hit in paper sim", bars

    last = df_future.iloc[-1]
    last_open = float(last["open"])
    last_close = float(last["close"])
    if side == "LONG":
        exit_price = min(last_open, last_close)
    else:
        exit_price = max(last_open, last_close)

    analysis = (
        f"Timeout exit (v10 conservative) @ {exit_price:.8f} | bars={bars} "
        f"last_open={last_open:.8f} last_close={last_close:.8f} "
        f"max_hi={max_hi:.8f} min_lo={min_lo:.8f}"
    )
    return exit_price, "TIME", analysis, bars


def summarize(trades_path: str):
    reasons = Counter()
    pnl = []
    closed = 0

    with open(trades_path, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            t = json.loads(line)
            if (
                t.get("closed_at")
                and t.get("exit_reason")
                and t.get("pnl_pct") is not None
            ):
                closed += 1
                reasons[t["exit_reason"]] += 1
                pnl.append(float(t["pnl_pct"]))

    print("\n=== SUMMARY v11.1 ===")
    print("file:", trades_path)
    print("closed:", closed)
    print("reasons:", dict(reasons))
    if pnl:
        pnl_sorted = sorted(pnl)

        def pct(p):
            if not pnl_sorted:
                return None
            k = int(round((p / 100) * (len(pnl_sorted) - 1)))
            return pnl_sorted[max(0, min(len(pnl_sorted) - 1, k))]

        print("winrate%:", round(100 * sum(x > 0 for x in pnl) / len(pnl), 2))
        print("avg pnl%:", round(st.mean(pnl), 3))
        print("median pnl%:", round(st.median(pnl), 3))
        print("p10 pnl%:", round(pct(10), 3))
        print("p90 pnl%:", round(pct(90), 3))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--episodes", type=int, default=200, help="how many independent episodes"
    )
    ap.add_argument("--seed0", type=int, default=1000)

    ap.add_argument("--horizon", type=int, default=12)
    ap.add_argument("--min-hist", type=int, default=40)
    ap.add_argument("--top-k", type=int, default=10)
    ap.add_argument("--shuffle-top", action="store_true")

    # anti-leak knobs (15m bars)
    ap.add_argument(
        "--purge",
        type=int,
        default=4,
        help="gap between history end and future start (15m bars)",
    )
    ap.add_argument(
        "--embargo", type=int, default=0, help="cooldown after EXIT (15m bars)"
    )

    # multi-window controls
    ap.add_argument(
        "--max-trades-per-episode",
        type=int,
        default=50,
        help="cap trades inside one episode",
    )

    # ✅ v11.1: multi-symbol
    ap.add_argument(
        "--symbols-per-episode",
        type=int,
        default=3,
        help="how many symbols to use inside one episode (from TOP list)",
    )
    ap.add_argument(
        "--max-symbol-tries",
        type=int,
        default=3,
        help="how many symbols to try per window before shifting i",
    )

    ap.add_argument("--outdir", default="runs/wf_v11_1", help="output directory")

    # gate knobs (v12 light)
    ap.add_argument(
        "--gate-rsi-hot-long",
        type=float,
        default=72.0,
        help="if weak/cautious LONG and RSI >= this -> skip",
    )
    ap.add_argument(
        "--gate-rsi-cold-short",
        type=float,
        default=28.0,
        help="if weak/cautious SHORT and RSI <= this -> skip",
    )

    args = ap.parse_args()

    os.makedirs(args.outdir, exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M%S")
    log_file = os.path.join(args.outdir, f"wf_v11_1_{ts}.log")
    trades_file = os.path.join(args.outdir, f"trades_wf_v11_1_{ts}.jsonl")

    logger.remove()
    logger.add(sys.stderr, level="INFO")
    logger.add(log_file, rotation="10 MB", level="INFO")

    settings = load_settings()

    # paper client + core
    client = PaperClient(balance_usdt=1000.0)
    risk = RiskManager(settings)
    store = TradeStore(trades_file)
    notifier = TelegramNotifier(settings.telegram.bot_token, settings.telegram.chat_id)
    engine = TradeEngine(client, risk, store, notifier)

    exp_store = ExperienceStoreV1(data_dir="data")
    analyzer = PostTradeAnalyzerV1(exp_store)
    policy = PolicyV1()
    summary = exp_store.load_summary()

    md = OfflineCSVMarketData("data")
    scanner = MarketScannerV2(md, limit_1m=1200, tf="15min")
    strat = SimpleTrendStrategyV3()

    fails = 0
    total_trades = 0

    # SKIP STATS
    windows_checked = 0
    conflict_skips = 0
    gate_skips = 0
    policy_skips = 0
    not_enough_data_skips = 0

    for ep in range(args.episodes):
        seed = args.seed0 + ep
        random.seed(seed)

        top = scanner.scan(TOP20_USDTM, top_k=args.top_k)
        if not top:
            print("❌ Scanner found 0 symbols (no CSV data).")
            fails += 1
            continue

        if args.shuffle_top:
            random.shuffle(top)

        # ✅ v11.1: беремо N символів на епізод (пул)
        sym_pool = top[: max(1, min(args.symbols_per_episode, len(top)))]

        # pre-load dfs for pool (and cache)
        pool = []
        for cand in sym_pool:
            df_1m = md.load_ohlcv(
                CandleRequest(symbol=cand.symbol, timeframe="1m", limit=1200)
            )
            df = resample_ohlcv(df_1m, "15min")
            pool.append((cand, df))

        # визначаємо валідний n (беремо найменший по пулу, щоб i не вилітав)
        min_n = min(len(df) for _, df in pool) if pool else 0
        if min_n < (args.min_hist + args.purge + args.horizon + 10):
            not_enough_data_skips += 1
            continue

        # стартовий індекс
        i = random.randint(args.min_hist, min_n - (args.purge + args.horizon) - 1)

        trades_in_ep = 0
        while trades_in_ep < args.max_trades_per_episode:
            if i < args.min_hist:
                i = args.min_hist
            if i > min_n - (args.purge + args.horizon) - 1:
                break

            windows_checked += 1
            took_trade = False

            # ✅ v11.1: у кожному вікні пробуємо кілька символів
            tries = 0
            for cand, df in pool:
                if tries >= max(1, args.max_symbol_tries):
                    break
                tries += 1

                if i > len(df) - (args.purge + args.horizon) - 1:
                    continue  # цей символ коротший — пропускаємо

                prefer_side = "SHORT" if "BEAR" in cand.reason else "LONG"

                df_hist = df.iloc[:i].copy()
                df_future = df.iloc[
                    i + args.purge : i + args.purge + args.horizon
                ].copy()
                if len(df_future) == 0:
                    continue

                signal = strat.build_signal_from_candles(
                    symbol=cand.symbol, df=df_hist, prefer_side=prefer_side
                )

                # tag notes
                signal.notes = (
                    signal.notes + "\n" if signal.notes else ""
                ) + f"Scanner: {cand.reason}"
                signal.notes = (
                    signal.notes + "\n" if signal.notes else ""
                ) + f"Regime: {cand.reason}"
                signal.notes = (
                    (signal.notes + "\n" if signal.notes else "")
                    + f"WF: ep={ep} seed={seed} i={i} purge={args.purge} horizon={args.horizon} embargo={args.embargo} "
                    + f"pool={len(pool)} tries={tries}/{args.max_symbol_tries}"
                )

                # conflict skip
                if "Align scanner=" in (signal.notes or ""):
                    conflict_skips += 1
                    continue

                # gate v12 light
                allow_gate, gate_reason = gate_v12_light(
                    signal, args.gate_rsi_hot_long, args.gate_rsi_cold_short
                )
                signal.notes = (
                    signal.notes + "\n" if signal.notes else ""
                ) + gate_reason
                if not allow_gate:
                    gate_skips += 1
                    continue

                decision = policy.decide(signal, summary)
                if not decision.allow:
                    policy_skips += 1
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

                exit_price, reason, analysis, bars_used = simulate_outcome_with_bars(
                    signal, df_future
                )
                engine.close_trade(
                    trade, exit_price=exit_price, reason=reason, analysis=analysis
                )

                summary = analyzer.record_closed_trade(
                    trade=trade,
                    exit_price=exit_price,
                    reason=reason,
                    analysis=analysis,
                    scanner_reason=cand.reason,
                )

                total_trades += 1
                trades_in_ep += 1

                # рухаємось вперед: purge + bars_used + embargo
                i = i + args.purge + bars_used + args.embargo
                took_trade = True
                break  # ✅ в цьому вікні ми вже взяли трейд

            if not took_trade:
                # якщо за це вікно не знайшли трейд ні по одному символу — зсуваємось на 1 бар
                i += 1

        # end episode

    print("log:", log_file)
    print("trades:", trades_file)
    print("fails:", fails)
    print("total_trades:", total_trades)

    print("\n=== SKIP STATS ===")
    print("windows_checked:", windows_checked)
    print("conflict_skips:", conflict_skips)
    print("gate_skips:", gate_skips)
    print("policy_skips:", policy_skips)
    print("not_enough_data_skips:", not_enough_data_skips)

    summarize(trades_file)


if __name__ == "__main__":
    main()
