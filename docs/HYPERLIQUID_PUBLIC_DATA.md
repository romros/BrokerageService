# Hyperliquid public market data

BrokerageService exposes a venue-isolated, read-only Hyperliquid adapter from
the `realtime_datalayer` role. It uses only the official public
`https://api.hyperliquid.xyz/info` endpoint. No API key, wallet, private key,
signature or order method is accepted.

## Endpoints

- `GET /venues` lists Ostium and Hyperliquid capabilities.
- `GET /venues/hyperliquid/health` checks the public market catalogue.
- `GET /venues/hyperliquid/symbols` returns normalized perp context.
- `GET /venues/hyperliquid/snapshot/{symbol}` returns context, BBO/L2 and
  recent public trades.
- `GET /venues/hyperliquid/ohlcv/{symbol}?tf=1m&limit=120` returns closed M1
  candles only.

The nginx gateway preserves these paths below `/realtime`, for example
`/realtime/venues/hyperliquid/snapshot/BTC`.

This first phase is a public pull-through contract. It does not yet persist a
venue-specific tick/L2 history or publish a WebSocket relay. Consumers that
need causal maker research must continue to model queue position, partial and
missing fills, spread and exact fees. A later recorder must use a distinct
venue namespace; Hyperliquid `BTC` must never be written into Ostium's
`BTCUSD` candle directory.

## Safety invariants

- Hyperliquid routes are GET-only.
- The client accepts only a small allowlist of public `/info` request types.
- The upstream host and path are fixed and credentialed URLs are rejected.
- Trading routes and the execution adapter factory are unchanged.
- Adding market data does not make a venue executable.
