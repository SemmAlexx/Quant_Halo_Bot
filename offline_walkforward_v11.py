import argparse
import os
import sys
import json
import time
import random
import statistics as st
import re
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


_RSI_RE = re.compile(r"RSI=([0-9]+(?:\.[0-9]+)?)")


def extract_rsi_from_notes(notes: str | None) -> float | None:
    if not notes:
        return None
    m = _RSI_RE.search(notes)
    if not m:
        return None
    try:
        return float(m.group(1))
    except Exception:
        return None


def gate_v12(signal, rsi_hot_long: float, rsi_cold_short: float):
    """
    Gate v12 (НЕ leaky): використовує тільки signal.notes (тобто history-derived текст).
    Активніший фільтр:
      - якщо weak/cautious і RSI перегрітий/перепроданий -> skip
    """
    side = str(signal.side).upper()
    notes = signal.notes or ""
    rsi = extract_rsi_from_notes(notes)

    weak = (
        ("Weak trend" in notes)
        or ("cautious" in notes)
        or ("EMA20≈EMA50" in notes)
        or ("EMA20\u2248EMA50" in notes)
    )

    if rsi is None:
        return True, "Gate v12: pass | rsi=NA"

    if weak:
        if side == "LONG" and rsi >= rsi_hot_long:
            return False, f"Gate v12: skip | weak+RSI={rsi:.1f} (>= {rsi_hot_long})"
        if side == "SHORT" and rsi <= rsi_cold_short:
            return False, f"Gate v12: skip | weak+RSI={rsi:.1f} (<= {rsi_cold_short})"

    return True, f"Gate v12: pass | rsi={rsi:.1f}"


def simulate_outcome_with_bars(signal, df_future):
    """
    (exit_price, reason, analysis, bars_used)
    Консервативно:
      - TP+SL в одному барі -> SL
      - TIME: v10 conservative (LONG min(open,close), SHORT max(open,close) останнього бару)
    analysis: SimHit + SimStats
    """
    side = str(signal.side).upper()
    stop = float(signal.stop_price)
    take = float(signal.take_price)

    bars = 0
    max_hi = -1e18
    min_lo = 1e18

    def closest_stats():
        if side == "LONG":
            closest_to_tp = max(0.0, take - max_hi)
            closest_to_sl = max(0.0, min_lo - stop)
        else:  # SHORT
            closest_to_tp = max(0.0, min_lo - take)
            closest_to_sl = max(0.0, stop - max_hi)
        return closest_to_tp, closest_to_sl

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
                ctp, csl = closest_stats()
                analysis = (
                    f"SimHit: SL (both TP/SL same bar -> conservative SL) | bars={bars}\n"
                    f"SimStats: max_hi={max_hi:.8f} min_lo={min_lo:.8f} stop={stop:.8f} take={take:.8f} "
                    f"closest_to_tp={ctp:.8f} closest_to_sl={csl:.8f}"
                )
                return stop, "SL", analysis, bars
            if hit_sl:
                ctp, csl = closest_stats()
                analysis = (
                    f"SimHit: SL | bars={bars}\n"
                    f"SimStats: max_hi={max_hi:.8f} min_lo={min_lo:.8f} stop={stop:.8f} take={take:.8f} "
                    f"closest_to_tp={ctp:.8f} closest_to_sl={csl:.8f}"
                )
                return stop, "SL", analysis, bars
            if hit_tp:
                ctp, csl = closest_stats()
                analysis = (
                    f"SimHit: TP | bars={bars}\n"
                    f"SimStats: max_hi={max_hi:.8f} min_lo={min_lo:.8f} stop={stop:.8f} take={take:.8f} "
                    f"closest_to_tp={ctp:.8f} closest_to_sl={csl:.8f}"
                )
                return take, "TP", analysis, bars
        else:
            hit_sl = hi >= stop
            hit_tp = lo <= take
            if hit_sl and hit_tp:
                ctp, csl = closest_stats()
                analysis = (
                    f"SimHit: SL (both TP/SL same bar -> conservative SL) | bars={bars}\n"
                    f"SimStats: max_hi={max_hi:.8f} min_lo={min_lo:.8f} stop={stop:.8f} take={take:.8f} "
                    f"closest_to_tp={ctp:.8f} closest_to_sl={csl:.8f}"
                )
                return stop, "SL", analysis, bars
            if hit_sl:
                ctp, csl = closest_stats()
                analysis = (
                    f"SimHit: SL | bars={bars}\n"
                    f"SimStats: max_hi={max_hi:.8f} min_lo={min_lo:.8f} stop={stop:.8f} take={take:.8f} "
                    f"closest_to_tp={ctp:.8f} closest_to_sl={csl:.8f}"
                )
                return stop, "SL", analysis, bars
            if hit_tp:
                ctp, csl = closest_stats()
                analysis = (
                    f"SimHit: TP | bars={bars}\n"
                    f"SimStats: max_hi={max_hi:.8f} min_lo={min_lo:.8f} stop={stop:.8f} take={take:.8f} "
                    f"closest_to_tp={ctp:.8f} closest_to_sl={csl:.8f}"
                )
                return take, "TP", analysis, bars

    last = df_future.iloc[-1]
    last_open = float(last["open"])
    last_close = float(last["close"])

    if side == "LONG":
        exit_price = min(last_open, last_close)
    else:
        exit_price = max(last_open, last_close)

    ctp, csl = closest_stats()
    analysis = (
        f"SimHit: TIME (v10 conservative) | bars={bars} "
        f"last_open={last_open:.8f} last_close={last_close:.8f} exit={exit_price:.8f}\n"
        f"SimStats: max_hi={max_hi:.8f} min_lo={min_lo:.8f} stop={stop:.8f} take={take:.8f} "
        f"closest_to_tp={ctp:.8f} closest_to_sl={csl:.8f}"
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

    print("\n=== SUMMARY v11 ===")
    print("file:", trades_path)
    print("closed:", closed)
    print("reasons:", dict(reasons))

    if pnl:
        pnl_sorted = sorted(pnl)

        def pct(p):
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

    ap.add_argument(
        "--purge",
        type=int,
        default=4,
        help="gap between history end and future start (15m bars)",
    )
    ap.add_argument(
        "--embargo", type=int, default=0, help="cooldown after EXIT (15m bars)"
    )

    ap.add_argument(
        "--max-trades-per-episode",
        type=int,
        default=50,
        help="cap trades inside one episode",
    )
    ap.add_argument("--outdir", default="runs/wf_v11", help="output directory")

    # ✅ Gate thresholds (щоб легко крутити з CLI)
    ap.add_argument(
        "--gate-rsi-hot-long",
        type=float,
        default=70.0,
        help="if weak/cautious LONG and RSI >= this -> skip",
    )
    ap.add_argument(
        "--gate-rsi-cold-short",
        type=float,
        default=30.0,
        help="if weak/cautious SHORT and RSI <= this -> skip",
    )

    args = ap.parse_args()

    os.makedirs(args.outdir, exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M%S")
    log_file = os.path.join(args.outdir, f"wf_v11_{ts}.log")
    trades_file = os.path.join(args.outdir, f"trades_wf_v11_{ts}.jsonl")

    logger.remove()
    logger.add(sys.stderr, level="INFO")
    logger.add(log_file, rotation="10 MB", level="INFO")

    settings = load_settings()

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

    # ✅ лічильники “скіків” (бо вони не в jsonl)
    gate_skips = 0
    conflict_skips = 0
    policy_skips = 0
    total_windows_checked = 0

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

        chosen = None
        chosen_df = None
        prefer_side = None

        for cand in top:
            df_1m = md.load_ohlcv(
                CandleRequest(symbol=cand.symbol, timeframe="1m", limit=1200)
            )
            df = resample_ohlcv(df_1m, "15min")
            if len(df) >= (args.min_hist + args.purge + args.horizon + 10):
                chosen = cand
                chosen_df = df
                prefer_side = "SHORT" if "BEAR" in cand.reason else "LONG"
                break

        if chosen is None:
            fails += 1
            continue

        df = chosen_df
        n = len(df)

        i = random.randint(args.min_hist, n - (args.purge + args.horizon) - 1)

        trades_in_ep = 0
        while trades_in_ep < args.max_trades_per_episode:
            if i < args.min_hist:
                i = args.min_hist
            if i > n - (args.purge + args.horizon) - 1:
                break

            total_windows_checked += 1

            df_hist = df.iloc[:i].copy()
            df_future = df.iloc[i + args.purge : i + args.purge + args.horizon].copy()
            if len(df_future) == 0:
                break

            signal = strat.build_signal_from_candles(
                symbol=chosen.symbol, df=df_hist, prefer_side=prefer_side
            )

            signal.notes = (
                signal.notes + "\n" if signal.notes else ""
            ) + f"Scanner: {chosen.reason}"
            signal.notes = (
                signal.notes + "\n" if signal.notes else ""
            ) + f"Regime: {chosen.reason}"
            signal.notes = (
                (signal.notes + "\n" if signal.notes else "")
                + f"WF: ep={ep} seed={seed} i={i} purge={args.purge} horizon={args.horizon} embargo={args.embargo}"
            )

            if "Align scanner=" in (signal.notes or ""):
                conflict_skips += 1
                i += 1
                continue

            allow_gate, gate_note = gate_v12(
                signal, args.gate_rsi_hot_long, args.gate_rsi_cold_short
            )
            signal.notes = (signal.notes + "\n" if signal.notes else "") + gate_note
            if not allow_gate:
                gate_skips += 1
                i += 1
                continue

            decision = policy.decide(signal, summary)
            if not decision.allow:
                policy_skips += 1
                i += 1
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
                scanner_reason=chosen.reason,
            )

            total_trades += 1
            trades_in_ep += 1

            i = i + args.purge + bars_used + args.embargo

    print("log:", log_file)
    print("trades:", trades_file)
    print("fails:", fails)
    print("total_trades:", total_trades)

    print("\n=== SKIP STATS ===")
    print("windows_checked:", total_windows_checked)
    print("conflict_skips:", conflict_skips)
    print("gate_skips:", gate_skips)
    print("policy_skips:", policy_skips)

    summarize(trades_file)


if __name__ == "__main__":
    main()
