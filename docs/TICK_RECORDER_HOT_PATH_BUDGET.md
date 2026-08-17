# Ostium tick-recorder hot-path budget

The realtime recorder preserves every accepted monotonic tick in the symbol's
daily JSONL file. Housekeeping is deliberately outside that per-tick hot path:

- `daily/LATEST_RUN.txt` is rewritten only when the UTC date changes;
- retention directories are scanned at most once per hour;
- direct calls to `_run_retention` remain available to tests and operations;
- JSONL writes, duplicate detection and public status counters are unchanged.

This reduces filesystem metadata churn for a 26-market, four-second poll loop
without lowering price frequency or dropping causal ticks. It is a data-layer
optimization only; it adds no credentials, wallet, signing or order capability.
