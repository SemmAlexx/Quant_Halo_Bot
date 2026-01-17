from __future__ import annotations

import argparse
import os
import random
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from loguru import logger

from bot_core.config.settings import load_settings
from bot_core.data.market_data import (
    CandleRequest,
    OfflineCSVMarketData,
    AutoMarketData,
)
from bot_core.data.resample_v2 import resample_ohlcv

# ✅ v2/v3 stack (Bybit-friendly)
from bot_core.data.trade_store_v2 import TradeStoreV2
from bot_core.risk.risk_manager_v2 import RiskManagerV2
from bot_core.trade_engine_v3 import TradeEngineV3

from bot_core.learning.experience_store_v1 import ExperienceStoreV1
from bot_core.learning.policy_v1 import PolicyV1
from bot_core.learning.post_trade_analyzer_v1 import PostTradeAnalyzerV1
from bot_core.market_scanner_v2 import MarketScannerV2
from bot_core.notifiers.telegram_notifier import TelegramNotifier
from bot_core.strategies.simple_trend_v3 import SimpleTrendStrategyV3


# NOTE: це “дефолтний” whitelist (40). Можеш передати більший через --symbols-file.
WHITELIST_USDT = [
    "BTCUSDT",
    "ETHUSDT",
    "SOLUSDT",
    "BNBUSDT",
    "XRPUSDT",
    "ADAUSDT",
    "DOGEUSDT",
    "TRXUSDT",
    "TONUSDT",
    "AVAXUSDT",
    "LTCUSDT",
    "DOTUSDT",
    "LINKUSDT",
    "NEARUSDT",
    "ATOMUSDT",
    "FILUSDT",
    "APTUSDT",
    "ARBUSDT",
    "OPUSDT",
    "INJUSDT",
    "MATICUSDT",
    "SUIUSDT",
    "SEIUSDT",
    "AAVEUSDT",
    "UNIUSDT",
    "DYDXUSDT",
    "GRTUSDT",
    "IMXUSDT",
    "ICPUSDT",
    "EGLDUSDT",
    "PEPEUSDT",
    "WIFUSDT",
    "FETUSDT",
    "RNDRUSDT",
    "RENDERUSDT",
    "KASUSDT",
    "TIAUSDT",
    "JASMYUSDT",
    "STXUSDT",
    "WLDUSDT",
]


@dataclass
class PaperClient:
    """Мінімальний клієнт, щоб TradeEngine могли працювати без біржі."""

    balance_usdt: float = 1000.0
    available: bool = False

    def get_available_usdt_balance(self) -> float:
        return float(self.balance_usdt)


def load_symbols_file(path: str) -> list[str]:
    """
    Optional: whitelist via file (one symbol per line).
    Supports comments (# ...) and empty lines.
    """
    out: list[str] = []
    if not path:
        return out
    if not os.path.exists(path):
        raise FileNotFoundError(f"symbols file not found: {path}")

    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            s = line.strip().upper()
            if not s or s.startswith("#"):
                continue
            s = s.replace(",", "").strip()
            if s:
                out.append(s)

    seen = set()
    dedup: list[str] = []
    for s in out:
        if s not in seen:
            seen.add(s)
            dedup.append(s)
    return dedup


def filter_symbols_with_csv_files(
    data_dir: str, symbols: list[str], tf: str = "1m"
) -> list[str]:
    """
    Fast paper/offline filter: keep only symbols that have ./data/{SYMBOL}_{tf}.csv present.
    Avoids loading CSV twice.
    """
    base = Path(data_dir)
    out: list[str] = []
    for s in symbols:
        fp = base / f"{s}_{tf}.csv"
        try:
            if fp.exists() and fp.is_file() and fp.stat().st_size > 0:
                out.append(s)
        except OSError:
            pass
    return out


def filter_symbols_with_live_klines(
    client, symbols: list[str], tf: str = "1m", category: str = "linear"
) -> list[str]:
    """
    LIVE filter: keep only symbols where Bybit returns non-empty klines.
    Fast: limit=5.
    """
    out: list[str] = []
    for s in symbols:
        try:
            interval = "1" if tf in ("1m", "1min") else tf.replace("m", "")
            resp = client.get_kline(
                category=category,
                symbol=s,
                interval=interval,
                limit=5,
            )
            rows = ((resp or {}).get("result") or {}).get("list") or []
            if rows:
                out.append(s)
            else:
                logger.warning(f"[LIVE FILTER] drop {s}: klines empty")
        except Exception as e:
            logger.warning(f"[LIVE FILTER] drop {s}: {e}")
    return out


def split_history_future(df, min_hist: int = 200, horizon: int = 48, purge: int = 0):
    """
    df -> (history, future) with purge gap to reduce leakage.
    purge: number of 15m candles to skip between history end and future start.
    """
    n = len(df)
    if n < (min_hist + purge + horizon + 10):
        return None, None

    i = random.randint(min_hist, n - (purge + horizon) - 1)
    hist = df.iloc[:i].copy()
    future = df.iloc[i + purge : i + purge + horizon].copy()
    return hist, future


def _extract_float(pattern: str, text: str):
    m = re.search(pattern, text or "")
    if not m:
        return None
    try:
        return float(m.group(1))
    except Exception:
        return None


def parse_scanner_reason(reason: str) -> dict:
    """
    reason example:
    'BULL | TF=15m | EMA20-EMA50=1.35% | RSI=62.4 | ATR%=1.45 | VolRatio=0.78 | Score=62.0'
    """
    out: dict = {}
    out["ema_gap_pct"] = _extract_float(r"EMA20-EMA50=([-0-9.]+)%", reason)
    out["rsi"] = _extract_float(r"RSI=([-0-9.]+)", reason)
    out["atr_pct"] = _extract_float(r"ATR%=([-0-9.]+)", reason)
    out["vol_ratio"] = _extract_float(r"VolRatio=([-0-9.]+)", reason)
    out["score"] = _extract_float(r"Score=([-0-9.]+)", reason)
    return out


def entry_gate_v12(prefer_side: str, signal_notes: str, scanner_reason: str):
    """М'який фільтр якості (v12)."""
    metrics = parse_scanner_reason(scanner_reason)
    rsi = metrics.get("rsi")
    vol = metrics.get("vol_ratio")
    ema_gap = metrics.get("ema_gap_pct")

    notes = signal_notes or ""
    weak = ("Weak trend" in notes) or ("EMA20≈EMA50" in notes)

    if prefer_side.upper() == "LONG" and rsi is not None and rsi >= 72.0:
        return False, f"Gate v12: skip LONG (RSI too high: {rsi:.1f})"
    if prefer_side.upper() == "SHORT" and rsi is not None and rsi <= 28.0:
        return False, f"Gate v12: skip SHORT (RSI too low: {rsi:.1f})"

    if weak:
        if vol is not None and vol < 0.90:
            return False, f"Gate v12: skip weak-trend (VolRatio low: {vol:.2f})"
        if ema_gap is not None and abs(ema_gap) < 0.80:
            return False, f"Gate v12: skip weak-trend (EMA gap small: {ema_gap:.2f}%)"

    return True, "Gate v12: pass"


def simulate_outcome(signal, df_future):
    """
    Консервативна симуляція:
    - якщо в одній свічці і SL і TP => SL
    - якщо нічого не сталося => TIME (консервативно)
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

    last = df_future.iloc[-1]
    last_open = float(last["open"])
    last_close = float(last["close"])

    if side == "LONG":
        exit_price = min(last_open, last_close)
    else:
        exit_price = max(last_open, last_close)

    return exit_price, "TIME", f"Timeout exit (v10 conservative) @ {exit_price:.8f}"


def _anchor_signal_to_future_open(signal, first_future_bar):
    """
    ✅ IMPORTANT anti-leakage (paper only):
    - зберігаємо геометрію SL/TP (відстані)
    - entry прив’язуємо до першої future свічки (open)
    """
    entry_future = float(first_future_bar["open"])

    e = float(signal.entry_price)
    sl = float(signal.stop_price)
    tp = float(signal.take_price)

    sl_dist = abs(e - sl)
    tp_dist = abs(tp - e)

    signal.entry_price = entry_future
    if str(signal.side).upper() == "LONG":
        signal.stop_price = entry_future - sl_dist
        signal.take_price = entry_future + tp_dist
    else:
        signal.stop_price = entry_future + sl_dist
        signal.take_price = entry_future - tp_dist

    # sanity
    if str(signal.side).upper() == "LONG":
        if not (signal.stop_price < signal.entry_price < signal.take_price):
            return False
    else:
        if not (signal.take_price < signal.entry_price < signal.stop_price):
            return False
    return True


def _apply_runtime_overrides(
    risk: RiskManagerV2, risk_frac: float | None, max_notional: float | None
):
    """
    Apply CLI overrides without assuming exact settings schema.
    We try common attribute names used across versions.
    """
    if risk_frac is not None:
        for attr in ("risk_frac", "risk_fraction", "risk_per_trade", "risk"):
            if hasattr(risk, attr):
                try:
                    setattr(risk, attr, float(risk_frac))
                    logger.info(f"Override: {attr}={float(risk_frac)}")
                    break
                except Exception:
                    pass

    if max_notional is not None:
        for attr in ("max_notional", "max_position_notional", "max_order_notional"):
            if hasattr(risk, attr):
                try:
                    setattr(risk, attr, float(max_notional))
                    logger.info(f"Override: {attr}={float(max_notional)}")
                    break
                except Exception:
                    pass


def main(
    paper: bool = False,
    dry_run: bool = False,
    horizon: int = 48,
    min_hist: int = 200,
    trades_file: str = "trades.jsonl",
    top_k: int = 10,
    shuffle_top: bool = False,
    seed: int | None = None,
    purge: int = 0,
    embargo: int = 0,
    symbols_file: str | None = None,
    risk_frac: float | None = None,
    max_notional: float | None = None,
) -> int:
    if seed is not None:
        random.seed(seed)

    settings = load_settings()

    if paper:
        client = PaperClient(balance_usdt=1000.0)
        notifier = TelegramNotifier(None, None)  # ✅ no telegram in paper
        print("🧾 PAPER режим: біржа НЕ використовується. Беремо дані з CSV.")
        md = OfflineCSVMarketData("data")
    else:
        # ✅ Bybit client
        from bot_core.exchange.bybit_client_v4 import (
            BinanceClientWrapperV4 as BinanceClientWrapper,
        )

        client = BinanceClientWrapper(settings)
        notifier = TelegramNotifier(
            settings.telegram.bot_token, settings.telegram.chat_id
        )

        # LIVE/online: беремо свічки з Bybit API (AutoMarketData сам вирішує online/offline)
        md = AutoMarketData(client=client, data_dir="data", category="linear")

    risk = RiskManagerV2(settings)
    _apply_runtime_overrides(risk, risk_frac=risk_frac, max_notional=max_notional)

    store = TradeStoreV2(trades_file)
    engine = TradeEngineV3(client, risk, store, notifier)

    exp_store = ExperienceStoreV1(data_dir="data")
    analyzer = PostTradeAnalyzerV1(exp_store)
    policy = PolicyV1()
    summary = exp_store.load_summary()

    if not getattr(client, "available", False):
        print("⚠️ OFFLINE режим: свічки беремо з CSV (біржа недоступна/вимкнена).")

    balance_usdt = float(client.get_available_usdt_balance() or 0.0)
    print("Available USDT balance:", balance_usdt)

    # ✅ HARD SAFETY: in LIVE mode without paper, no balance = no trade (prevents qty=0 trades)
    if (not paper) and (not dry_run) and balance_usdt <= 0.0:
        print("⛔ LIVE blocked: balance_usdt=0. Fund your Bybit UNIFIED account first.")
        return 0

    limit_1m = 1200 if paper else 1200
    scanner = MarketScannerV2(md, limit_1m=limit_1m, tf="15min")

    # ---- Universe selection (whitelist) ----
    file_symbols: list[str] = []
    if symbols_file:
        try:
            file_symbols = load_symbols_file(symbols_file)
        except Exception as e:
            print(f"⚠️ symbols file error: {e} (fallback to built-in whitelist)")
            file_symbols = []

    universe = file_symbols if file_symbols else WHITELIST_USDT

    # ✅ Paper/offline: keep only symbols with CSV present (live НЕ фільтруємо по CSV!)
    if paper:
        universe = filter_symbols_with_csv_files("data", universe, tf="1m")
    else:
        # LIVE: keep only symbols that have LIVE klines on Bybit
        universe = filter_symbols_with_live_klines(
            client, universe, tf="1m", category="linear"
        )

    if not universe:
        print(
            "❌ Universe is empty. Add CSVs to ./data or provide a valid --symbols-file."
        )
        return 0

    top = scanner.scan(universe, top_k=top_k)
    if not top:
        print("❌ Scanner found 0 symbols (no usable data).")
        return 0

    if shuffle_top:
        random.shuffle(top)

    print("\n=== SCAN TOP ===")
    for r in top[: min(10, len(top))]:
        print(f"{r.symbol}: {r.score:.1f} | {r.reason}")

    chosen = None
    chosen_signal = None
    chosen_future = None
    chosen_reason = None

    strat = SimpleTrendStrategyV3()

    for candidate in top:
        prefer_side = "SHORT" if "BEAR" in (candidate.reason or "") else "LONG"

        df_1m = md.load_ohlcv(
            CandleRequest(symbol=candidate.symbol, timeframe="1m", limit=limit_1m)
        )
        if df_1m is None or len(df_1m) < 600:
            continue

        df_15m = resample_ohlcv(df_1m, "15min")

        if paper:
            df_hist, df_future = split_history_future(
                df_15m, min_hist=min_hist, horizon=horizon, purge=purge
            )
            if df_hist is None or df_future is None or len(df_future) == 0:
                print(
                    f"⛔ Not enough candles for paper sim on {candidate.symbol} → skip"
                )
                continue
        else:
            # LIVE: беремо тільки історію (останні min_hist барів)
            if len(df_15m) < (min_hist + 10):
                print(
                    f"⛔ Not enough 15m history for LIVE on {candidate.symbol} → skip"
                )
                continue
            df_hist = df_15m.iloc[-min_hist:].copy()
            df_future = None

        signal = strat.build_signal_from_candles(
            symbol=candidate.symbol, df=df_hist, prefer_side=prefer_side
        )

        signal.notes = (
            signal.notes + "\n" if signal.notes else ""
        ) + f"Scanner: {candidate.reason}"

        ok, why = entry_gate_v12(
            prefer_side=prefer_side,
            signal_notes=signal.notes,
            scanner_reason=candidate.reason,
        )
        if not ok:
            print(f"⛔ {why} on {candidate.symbol} → skip")
            continue
        signal.notes = (signal.notes + "\n" if signal.notes else "") + why

        if "Align scanner=" in (signal.notes or ""):
            print(f"⛔ Gate: conflict on {candidate.symbol} → skip")
            continue

        # ✅ Paper only: anchor entry/SL/TP to future open to avoid leakage
        if paper:
            if not _anchor_signal_to_future_open(signal, df_future.iloc[0]):
                print(f"⛔ Anchor sanity failed on {candidate.symbol} → skip")
                continue
            signal.notes = (signal.notes + "\n" if signal.notes else "") + (
                "Anchor: entry/SL/TP shifted to first future open"
            )

        chosen = candidate
        chosen_signal = signal
        chosen_future = df_future
        chosen_reason = candidate.reason
        break

    if not chosen:
        print("⛔ Gate: no aligned setup in TOP list → SKIP cycle.")
        return 0

    best = chosen
    signal = chosen_signal

    print(f"\n✅ Selected (aligned): {best.symbol} (score={best.score:.1f})")
    print(f"\nSignal: {signal.strategy} | {signal.symbol} | {signal.side}")
    print(
        f"Entry={signal.entry_price:.6f}, Stop={signal.stop_price:.6f}, "
        f"Take={signal.take_price:.6f}, Lev={signal.leverage}"
    )
    print("Notes:", signal.notes)

    _ = embargo  # reserved for v11 multi-window

    decision = policy.decide(signal, summary)
    if not decision.allow:
        print(f"⛔ Policy block: {decision.reason}")
        return 0
    if decision.leverage != signal.leverage:
        print(f"⚙️ Policy: {decision.reason}")
        signal.leverage = decision.leverage

    # ✅ DRY-RUN: нічого не відкриваємо/не закриваємо — тільки показуємо
    if dry_run and (not paper):
        logger.warning(
            f"[DRY-RUN] Would OPEN trade: {signal.symbol} {signal.side} "
            f"entry={signal.entry_price:.6f} stop={signal.stop_price:.6f} "
            f"take={signal.take_price:.6f} lev={signal.leverage}"
        )
        print("🧪 DRY-RUN enabled (--no-trade): ордери НЕ відправляємо. Завершую цикл.")
        return 0

    # ✅ HARD SAFETY #2: don't allow zero-sized trades in LIVE
    if (not paper) and (not dry_run) and balance_usdt <= 0.0:
        print("⛔ LIVE blocked: balance_usdt=0. Fund your Bybit UNIFIED account first.")
        return 0

    # відкриваємо угоду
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

    # ✅ Paper: симулюємо закриття (LIVE — НЕ закриваємо симуляцією!)
    if paper:
        exit_price, reason, analysis = simulate_outcome(signal, chosen_future)
        engine.close_trade(
            trade, exit_price=exit_price, reason=reason, analysis=analysis
        )

        summary = analyzer.record_closed_trade(
            trade=trade,
            exit_price=exit_price,
            reason=reason,
            analysis=analysis,
            scanner_reason=chosen_reason or best.reason,
        )

        print(
            "🧠 Learning saved | strategy stats:",
            summary.get("by_strategy", {}).get(signal.strategy, {}),
        )
        print("\n✅ Done. Check trades file and Telegram (if enabled).")
        print(f"🧾 Trades file: {trades_file}")
    else:
        print(
            "✅ LIVE: trade opened (or order placed by engine). No paper simulation/auto-close here."
        )
        print(f"🧾 Trades file: {trades_file}")

    return 0


def cli_main() -> int:
    p = argparse.ArgumentParser()

    # mode
    p.add_argument("--paper", action="store_true", help="Run in paper/offline mode")
    p.add_argument("--live", action="store_true", help="Use live exchange (Bybit)")
    p.add_argument(
        "--no-trade", action="store_true", help="Dry-run: do not place orders"
    )

    # logging
    p.add_argument("--log-file", default="bot.log")

    # sim params (paper)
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

    # outputs
    p.add_argument(
        "--trades-file", default="trades.jsonl", help="Where to append trades (.jsonl)"
    )

    # scanner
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

    # leakage controls (paper)
    p.add_argument(
        "--purge", type=int, default=4, help="15m bars gap between history and future"
    )
    p.add_argument(
        "--embargo",
        type=int,
        default=4,
        help="15m bars embargo after close (reserved for v11)",
    )

    # universe
    p.add_argument(
        "--symbols-file",
        default=None,
        help="Optional path to whitelist file (one symbol per line).",
    )

    # runtime risk overrides
    p.add_argument(
        "--risk-frac",
        type=float,
        default=None,
        help="Override risk fraction (e.g. 0.001)",
    )
    p.add_argument(
        "--max-notional", type=float, default=None, help="Cap position notional in USDT"
    )

    args, unknown = p.parse_known_args()

    # paper should be off if --live is passed
    paper = bool(args.paper) and (not bool(args.live))
    dry_run = bool(args.no_trade)

    logger.remove()
    logger.add(sys.stderr, level="INFO")
    logger.add(args.log_file, rotation="10 MB", level="INFO")

    logger.info(
        f"START run_bot.py paper={paper} live={args.live} dry_run={dry_run} unknown={unknown} log_file={args.log_file} "
        f"horizon={args.horizon} min_hist={args.min_hist} trades_file={args.trades_file} "
        f"top_k={args.top_k} shuffle_top={args.shuffle_top} seed={args.seed} "
        f"purge={args.purge} embargo={args.embargo} symbols_file={args.symbols_file} "
        f"risk_frac={args.risk_frac} max_notional={args.max_notional}"
    )

    return main(
        paper=paper,
        dry_run=dry_run,
        horizon=args.horizon,
        min_hist=args.min_hist,
        trades_file=args.trades_file,
        top_k=args.top_k,
        shuffle_top=args.shuffle_top,
        seed=args.seed,
        purge=args.purge,
        embargo=args.embargo,
        symbols_file=args.symbols_file,
        risk_frac=args.risk_frac,
        max_notional=args.max_notional,
    )


if __name__ == "__main__":
    raise SystemExit(cli_main())
