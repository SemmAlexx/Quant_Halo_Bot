#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os
import time
import hmac
import hashlib
import json
import requests
from urllib.parse import urlencode

# Bybit v5 API (Derivatives)
BASE = "https://api.bybit.com"


# ---------- SIGNING (Bybit v5) ----------
def _sign_v5(
    api_secret: str, ts_ms: int, api_key: str, recv_window: str, payload_str: str
) -> str:
    """
    Bybit v5 signature:
      sign = HMAC_SHA256(secret, timestamp + api_key + recv_window + payload)
    payload for GET = querystring (e.g. "category=linear&symbol=BTCUSDT")
    payload for POST = raw JSON string (e.g. '{"category":"linear"}')
    """
    msg = f"{ts_ms}{api_key}{recv_window}{payload_str}"
    return hmac.new(
        api_secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def _headers_v5(
    api_key: str, api_secret: str, payload_str: str, recv_window: str = "5000"
) -> dict:
    ts_ms = int(time.time() * 1000)
    sign = _sign_v5(api_secret, ts_ms, api_key, recv_window, payload_str)
    return {
        "X-BAPI-API-KEY": api_key,
        "X-BAPI-TIMESTAMP": str(ts_ms),
        "X-BAPI-RECV-WINDOW": recv_window,
        "X-BAPI-SIGN": sign,
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0",
    }


def _print_resp(tag: str, r: requests.Response, limit: int = 600) -> None:
    print(f"\n{tag} -> {r.status_code}")
    ct = r.headers.get("content-type", "")
    print("content-type:", ct)
    text = r.text if r.text else ""
    print(text[:limit])


# ---------- PUBLIC ----------
def call_public(path: str, params: dict | None = None):
    params = params or {}
    qs = f"?{urlencode(params)}" if params else ""
    url = f"{BASE}{path}{qs}"
    r = requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0"})
    _print_resp(f"PUBLIC GET {path}{qs}", r, limit=500)
    return r


# ---------- PRIVATE ----------
def call_private_get(path: str, api_key: str, api_secret: str, params: dict):
    """
    Signed GET for Bybit v5:
      payload_str = querystring (no leading '?')
    """
    payload_str = urlencode(params) if params else ""
    url = f"{BASE}{path}"
    if payload_str:
        url += "?" + payload_str

    headers = _headers_v5(api_key, api_secret, payload_str)
    r = requests.get(url, timeout=20, headers=headers)
    _print_resp(f"PRIVATE GET {path}", r)
    return r


def main():
    # read Bybit keys (also allow generic API_KEY/API_SECRET)
    api_key = os.getenv("BYBIT_API_KEY") or os.getenv("API_KEY")
    api_secret = os.getenv("BYBIT_API_SECRET") or os.getenv("API_SECRET")

    print("Has BYBIT_API_KEY:", bool(api_key))
    print("Has BYBIT_API_SECRET:", bool(api_secret))

    # 1) Public checks
    # time
    call_public("/v5/market/time")
    # instruments (linear) - similar to exchangeInfo
    call_public("/v5/market/instruments-info", {"category": "linear", "limit": 5})

    # 2) Private checks (derivatives account + wallet)
    if not api_key or not api_secret:
        print(
            "\n!! Missing API keys in env. Export BYBIT_API_KEY / BYBIT_API_SECRET and re-run."
        )
        return

    # Derivatives account info
    call_private_get("/v5/account/info", api_key, api_secret, {})

    # Wallet balance (derivatives/linear)
    call_private_get(
        "/v5/account/wallet-balance", api_key, api_secret, {"accountType": "UNIFIED"}
    )

    # Positions (linear) - closest "futures account visibility"
    call_private_get(
        "/v5/position/list", api_key, api_secret, {"category": "linear", "limit": 10}
    )


if __name__ == "__main__":
    main()
