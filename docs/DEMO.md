# Offline log-analysis walkthrough

```sh
python3 analyze_trades_v1.py examples/demo_trades.ndjson --top 2
```

This calls the existing standard-library analyzer with a five-line synthetic
fixture. Four entries are closed; the fifth is open-only and is excluded from
realized-result aggregation. The invented values sum to zero.

The report demonstrates parsing, grouping, basic metrics and summaries by symbol
and fixture label. It is not a market-data replay, live trade or performance claim.
The two symbol names are fictional. No real strategy settings or private trade
logs are added by this example.

To inspect the structured result directly:

```sh
python3 -c 'from analyze_trades_v1 import compute_metrics; print(compute_metrics("examples/demo_trades.ndjson"))'
```

No dependencies need to be installed for these two commands. Do not source an
environment file or run the trading entry point to reproduce this demonstration.

[Captured output from the verified command](demo-output.txt) is included for review.
