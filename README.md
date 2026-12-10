# Quant Halo — Python Research & Data Pipeline

An experimental Python repository for offline candle processing, market scanning,
rule-based strategy selection, paper simulation and trade-log analysis. It also
contains Binance and Telegram adapters. This is a development/research project;
live operation and financial performance are not established by this portfolio.

The example below runs the existing log analyzer against a **synthetic fixture**.
It needs no exchange account, bot token, market download or third-party package.

## Run the offline example

With Python 3.10 or newer, from the repository root:

```sh
python3 analyze_trades_v1.py examples/demo_trades.ndjson --top 2
```

The fixture contains four closed demonstration records and one open-only record.
The analyzer reports 4 closed records and a total of `0.00` for the sample's
invented P&L values. These numbers verify parsing and aggregation, not a trading
result. See the [walkthrough](docs/DEMO.md) and [verification notes](docs/VERIFICATION.md).

## Engineering in the existing code

| Area | Location | Implementation |
| --- | --- | --- |
| Candle input | `bot_core/data/market_data.py` | CSV loading, numeric normalization and bounded history selection |
| Time aggregation | `bot_core/data/resample_v2.py` | OHLCV resampling |
| Scanner | `bot_core/market_scanner_v2.py` | Computes candidate features from local candle data |
| Strategy modules | `bot_core/strategies/` | Rule-based signal generation and registry selection |
| Risk configuration | `bot_core/risk/`, `bot_core/config/settings.py` | Position-sizing helpers and configurable limits |
| Simulation | `run_bot.py`, `offline_walkforward_v*.py` | Paper and walk-forward experiment paths |
| Persistence | `bot_core/data/`, `bot_core/learning/` | Trade records, experience summaries and policy statistics |
| Analysis | `analyze_trades_v1.py`, `analyze_trades_leaks_v*.py` | Event-log aggregation and diagnostic reports |
| Integrations | `bot_core/exchange/`, `bot_core/notifiers/` | Binance client wrappers and optional Telegram notifications |

This repository retains several historical experiment versions, including a file
explicitly named `offline_walkforward_v7.broken.py`. Numbered scripts are research
iterations, not a set of separately qualified releases. The `bot_core/ai/`
namespace does not establish an implemented LLM or trained-model integration.

## Architecture

```mermaid
flowchart LR
  CSV[Local candle CSV] --> Resample[Resampling and features]
  Resample --> Scan[Candidate scanning]
  Scan --> Rules[Rule-based strategy selection]
  Rules --> Sim[Paper / walk-forward experiments]
  Sim --> Log[Trade event records]
  Log --> Report[Offline analysis]
  Log --> Policy[Experience summaries and policies]
```

The portfolio demo enters at **Trade event records → Offline analysis**. It does
not run the trading engine, contact Binance or send Telegram messages.

## Configuration and dependencies

The small analyzer demo uses Python's standard library. Other experiment paths
use dependencies in `requirements.txt`; that file currently has unpinned versions
and is not a reproducible production environment specification.

The application reads environment variables. `.env.example` documents their names
with empty credentials; a `.env` file is not automatically loaded by
`load_settings()`. Real credentials and personal chat identifiers belong only in
your local environment. Never copy configuration from historical commits.

`run_bot.py` defaults to its non-paper path. Its `--paper` flag switches the
exchange client, but Telegram can still send notifications when configured.
Do not treat that flag alone as a general no-network guarantee. Live trading,
exchange connectivity and notifications were not run during this portfolio update.

## Data, rights and status

`generate_top20_candles.py` creates synthetic candle data. The provenance of the
historically checked-in CSVs has not been independently established; do not
represent them as verified exchange history. The new example uses only invented
`DEMO_A` / `DEMO_B` records and contains no account or customer data.

No project-wide open-source license is currently specified. Public visibility
does not grant a new reuse license. Third-party packages retain their own terms.

The portfolio changes add documentation, a strategy-free sample and credential
file hygiene. Existing trading logic, parameters and private local project copies
are unchanged. Backtest and sample output do not establish future performance.
