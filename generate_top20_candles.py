import csv
import random
from datetime import datetime, timedelta
from pathlib import Path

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

# Базові ціни, щоб виглядало правдоподібно
BASE_PRICE = {
    "BTCUSDT": 50000,
    "ETHUSDT": 2500,
    "BNBUSDT": 300,
    "SOLUSDT": 90,
    "XRPUSDT": 0.6,
    "ADAUSDT": 0.5,
    "DOGEUSDT": 0.08,
    "TRXUSDT": 0.11,
    "TONUSDT": 2.5,
    "AVAXUSDT": 35,
    "DOTUSDT": 7,
    "LINKUSDT": 15,
    "MATICUSDT": 0.9,
    "LTCUSDT": 75,
    "BCHUSDT": 250,
    "ATOMUSDT": 9,
    "ETCUSDT": 25,
    "FILUSDT": 6,
    "APTUSDT": 10,
    "NEARUSDT": 4,
}

DATA_DIR = Path("data")
TIMEFRAME = "1m"
ROWS = 1200  # ~20 годин 1m


def gen_series(symbol: str):
    start_price = float(BASE_PRICE.get(symbol, 10.0))
    # Волатильність: великі монети менша, малі — більша
    if symbol in ("BTCUSDT", "ETHUSDT"):
        vol = 0.0015
    elif symbol in ("BNBUSDT", "SOLUSDT", "AVAXUSDT", "LINKUSDT"):
        vol = 0.0025
    else:
        vol = 0.0035

    price = start_price
    timestamp = datetime.utcnow() - timedelta(minutes=ROWS)

    out_path = DATA_DIR / f"{symbol}_{TIMEFRAME}.csv"
    with out_path.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["timestamp", "open", "high", "low", "close", "volume"])

        # додаємо легкий тренд, щоб сканер мав що ловити
        drift = random.uniform(-0.00015, 0.00015)

        for _ in range(ROWS):
            open_p = price
            move = random.uniform(-vol, vol) + drift
            close_p = max(0.0000001, open_p * (1 + move))

            # High/Low
            wick = random.uniform(0.0, vol * 0.8)
            high = max(open_p, close_p) * (1 + wick)
            low = min(open_p, close_p) * (1 - wick)

            # Volume: базовий + випадковий сплеск
            base_vol = (
                random.uniform(50, 250) if open_p > 100 else random.uniform(1000, 8000)
            )
            spike = 1.0 + (random.random() ** 8) * random.uniform(
                0, 5
            )  # рідкісні сплески
            volume = base_vol * spike

            ts_ms = int(timestamp.timestamp() * 1000)
            w.writerow(
                [
                    ts_ms,
                    round(open_p, 8),
                    round(high, 8),
                    round(low, 8),
                    round(close_p, 8),
                    round(volume, 2),
                ]
            )

            price = close_p
            timestamp += timedelta(minutes=1)


def main():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    for s in TOP20_USDTM:
        gen_series(s)
    print(
        f"✅ Generated {len(TOP20_USDTM)} CSV files in ./data (timeframe={TIMEFRAME}, rows={ROWS})"
    )


if __name__ == "__main__":
    main()
