# US-session carry-forward guard

At a closed-to-open transition, a successful first price poll must not create
a flat candle for the immediately preceding closed minute. Before seeding a
quiet previous-minute bucket, the Ostium ingest service now checks that exact
bucket through the canonical per-symbol market-hours function.

This fixes the observed 09:29 America/New_York carry-forward candle for US
stocks while preserving the existing quiet-minute behavior during an open
session. The change affects public market data only and introduces no trading
or order capability.
