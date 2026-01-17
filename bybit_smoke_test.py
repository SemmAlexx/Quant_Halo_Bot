#!/usr/bin/env python3
from __future__ import annotations

import os
import sys
import time
from dataclasses import dataclass
from typing import Any, Optional

from pybit.unified_trading import HTTP


@dataclass
class SmokeResult:
    ok: bool
    name: str
    detail: str


def _env_bool(name: str, default: bool = False) -> bool:
    v = (os.getenv(name) or "").strip().lower()
    if not v:
        return default
    return v in ("1", "true", "yes", "y", "on")


def _short(x: Any, n: int = 400) -> str:
    s = str(x)
    return s if len(s) <= n else s[:n] + " ..."


def _get_session() -> HTTP:
    api_key = os.getenv("BYBIT_API_KEY") or os.getenv("API_KEY") or ""
    api_secret = os.getenv("BYBIT_API_SECRET") or os.getenv("API_SECRET") or ""
    if not api_key or not api_secret:
        raise RuntimeError(
            "Missing API keys. Set BYBIT_API_KEY and BYBIT_API_SECRET (or API_KEY/API_SECRET)."
        )

    testnet = _env_bool("BYBIT_TESTNET", False)
    return HTTP(testnet=testnet, api_key=api_key, api_secret=api_secret)


def check_time(session: HTTP) -> SmokeResult:
    try:
        r = session.get_server_time()
        # expected: {"retCode":0,"result":{"timeSecond":"...","timeNano":"..."}...}
        ok = (r or {}).get("retCode") == 0
        return SmokeResult(ok, "server_time", _short(r))
    except Exception as e:
        return SmokeResult(False, "server_time", f"EXC: {e}")


def check_instrument(
    session: HTTP, symbol: str, category: str = "linear"
) -> SmokeResult:
    try:
        r = session.get_instruments_info(category=category, symbol=symbol)
        ok = (r or {}).get("retCode") == 0
        # also ensure list not empty
        items = (((r or {}).get("result") or {}).get("list")) or []
        ok = ok and (len(items) > 0)
        return SmokeResult(
            ok,
            "instrument_info",
            f"symbol={symbol} category={category} -> { _short(items[:1]) }",
        )
    except Exception as e:
        return SmokeResult(False, "instrument_info", f"EXC: {e}")


def check_balance(session: HTTP, coin: str = "USDT") -> SmokeResult:
    try:
        # Unified accounts: wallet-balance
        r = session.get_wallet_balance(accountType="UNIFIED", coin=coin)
        ok = (r or {}).get("retCode") == 0
        return SmokeResult(ok, "wallet_balance", _short(r))
    except Exception as e:
        return SmokeResult(False, "wallet_balance", f"EXC: {e}")


def check_positions(
    session: HTTP, symbol: str, category: str = "linear"
) -> SmokeResult:
    try:
        r = session.get_positions(category=category, symbol=symbol)
        ok = (r or {}).get("retCode") == 0
        pos_list = (((r or {}).get("result") or {}).get("list")) or []
        # Not an error if empty; ok means API worked
        return SmokeResult(ok, "positions", f"symbol={symbol} -> { _short(pos_list) }")
    except Exception as e:
        return SmokeResult(False, "positions", f"EXC: {e}")


def main() -> int:
    symbol = (os.getenv("BYBIT_SYMBOL") or "BTCUSDT").strip().upper()
    category = (
        (os.getenv("BYBIT_CATEGORY") or "linear").strip().lower()
    )  # linear / inverse / spot

    print("Bybit smoke test (NO TRADING)")
    print("  BYBIT_TESTNET:", _env_bool("BYBIT_TESTNET", False))
    print("  symbol:", symbol, "category:", category)
    print("  has key:", bool(os.getenv("BYBIT_API_KEY") or os.getenv("API_KEY")))
    print(
        "  has secret:", bool(os.getenv("BYBIT_API_SECRET") or os.getenv("API_SECRET"))
    )
    print("-" * 60)

    try:
        session = _get_session()
    except Exception as e:
        print("❌ session init failed:", e)
        return 1

    tests = [
        check_time(session),
        check_instrument(session, symbol=symbol, category=category),
        check_balance(session, coin="USDT"),
        check_positions(session, symbol=symbol, category=category),
    ]

    ok_all = True
    for t in tests:
        mark = "✅" if t.ok else "❌"
        print(f"{mark} {t.name}: {t.detail}")
        ok_all = ok_all and t.ok

    print("-" * 60)
    if ok_all:
        print("✅ ALL OK — Bybit API reachable, auth works, basic endpoints OK.")
        return 0
    else:
        print(
            "❌ SOME TESTS FAILED — see logs above (most often: wrong key perms / wrong account type / testnet mismatch)."
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
