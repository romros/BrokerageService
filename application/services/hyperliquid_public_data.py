"""Hyperliquid public market-data adapter.

This module deliberately exposes only Hyperliquid's public ``/info`` API.  It
does not accept credentials and contains no wallet, signing or order methods.
"""

from __future__ import annotations

import asyncio
import math
import re
import time
from typing import Any
from urllib.parse import urlsplit

import httpx


DEFAULT_INFO_URL = "https://api.hyperliquid.xyz/info"
PUBLIC_REQUEST_TYPES = frozenset({"metaAndAssetCtxs", "l2Book", "recentTrades", "candleSnapshot"})
_SYMBOL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")


def normalize_symbol(symbol: str) -> str:
    value = str(symbol or "").strip()
    if not _SYMBOL.fullmatch(value):
        raise ValueError("invalid Hyperliquid symbol")
    return value


def validate_public_info_url(url: str) -> str:
    parsed = urlsplit(str(url or ""))
    if parsed.scheme != "https" or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Hyperliquid data URL must be an HTTPS origin without credentials")
    if parsed.hostname != "api.hyperliquid.xyz" or parsed.port not in (None, 443):
        raise ValueError("Hyperliquid data URL must use the official public host")
    if parsed.path.rstrip("/") != "/info":
        raise ValueError("Hyperliquid data URL must target the public /info endpoint")
    return str(url).rstrip("/")


def _finite(value: Any, default: float | None = None) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def normalize_markets(payload: Any) -> list[dict]:
    if not isinstance(payload, list) or len(payload) != 2:
        raise ValueError("invalid Hyperliquid meta/context response")
    meta, contexts = payload
    universe = meta.get("universe") if isinstance(meta, dict) else None
    if not isinstance(universe, list) or not isinstance(contexts, list) or len(universe) != len(contexts):
        raise ValueError("Hyperliquid universe/context mismatch")
    rows = []
    for asset, context in zip(universe, contexts):
        if not isinstance(asset, dict) or not isinstance(context, dict):
            continue
        try:
            symbol = normalize_symbol(asset.get("name"))
        except ValueError:
            continue
        mark = _finite(context.get("markPx"))
        mid = _finite(context.get("midPx"), mark)
        if mark is None or mid is None or mark <= 0 or mid <= 0:
            continue
        rows.append({
            "symbol": symbol,
            "mark": mark,
            "mid": mid,
            "oracle": _finite(context.get("oraclePx"), mark),
            "funding": _finite(context.get("funding"), 0.0),
            "open_interest": _finite(context.get("openInterest"), 0.0),
            "day_notional_volume": _finite(context.get("dayNtlVlm"), 0.0),
            "max_leverage": _finite(asset.get("maxLeverage"), 1.0),
            "size_decimals": max(0, int(_finite(asset.get("szDecimals"), 0.0) or 0)),
        })
    return rows


def normalize_l2(payload: Any, levels: int = 5) -> dict:
    if not isinstance(payload, dict) or not isinstance(payload.get("levels"), list) or len(payload["levels"]) != 2:
        raise ValueError("invalid Hyperliquid order book")
    normalized = []
    for side in payload["levels"]:
        if not isinstance(side, list):
            raise ValueError("invalid Hyperliquid order-book side")
        rows = []
        for row in side[:levels]:
            px, size = _finite(row.get("px") if isinstance(row, dict) else None), _finite(row.get("sz") if isinstance(row, dict) else None)
            if px is not None and size is not None and px > 0 and size >= 0:
                rows.append({"price": px, "size": size, "orders": int(row.get("n") or 0)})
        normalized.append(rows)
    bids, asks = normalized
    if not bids or not asks or bids[0]["price"] >= asks[0]["price"]:
        raise ValueError("empty or crossed Hyperliquid order book")
    mid = (bids[0]["price"] + asks[0]["price"]) / 2
    return {
        "exchange_ts_ms": int(payload.get("time") or 0),
        "bids": bids,
        "asks": asks,
        "best_bid": bids[0]["price"],
        "best_ask": asks[0]["price"],
        "mid": mid,
        "spread_bps": (asks[0]["price"] - bids[0]["price"]) / mid * 10_000,
    }


def normalize_trades(payload: Any, limit: int = 200) -> list[dict]:
    if not isinstance(payload, list):
        raise ValueError("invalid Hyperliquid trades response")
    rows, seen = [], set()
    for row in payload:
        if not isinstance(row, dict):
            continue
        trade_id = str(row.get("tid") or row.get("hash") or "")
        identity = (trade_id, int(row.get("time") or 0))
        if identity in seen:
            continue
        seen.add(identity)
        price, size = _finite(row.get("px")), _finite(row.get("sz"))
        if price is None or size is None or price <= 0 or size < 0 or row.get("side") not in ("A", "B"):
            continue
        rows.append({"trade_id": trade_id or None, "ts_ms": identity[1],
                     "side": "buy" if row["side"] == "B" else "sell",
                     "price": price, "size": size, "notional": price * size})
    return sorted(rows, key=lambda row: row["ts_ms"])[-limit:]


def normalize_candles(payload: Any, symbol: str, limit: int, now_ms: int | None = None) -> dict:
    if not isinstance(payload, list):
        raise ValueError("invalid Hyperliquid candle response")
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    deduped = {}
    for row in payload:
        if not isinstance(row, dict):
            continue
        ts_ms = int(row.get("t") or 0)
        values = [_finite(row.get(key)) for key in ("o", "h", "l", "c", "v")]
        if ts_ms <= 0 or ts_ms + 60_000 > now_ms or any(value is None for value in values):
            continue
        o, h, low, close, volume = values
        if min(o, h, low, close) <= 0 or low > min(o, close) or h < max(o, close):
            continue
        deduped[ts_ms] = {"ts": ts_ms // 1000, "open": o, "high": h, "low": low,
                          "close": close, "volume": volume}
    candles = [deduped[key] for key in sorted(deduped)][-limit:]
    missing = sum(max(0, (candles[index]["ts"] - candles[index - 1]["ts"]) // 60 - 1)
                  for index in range(1, len(candles)))
    return {"venue": "hyperliquid", "public_data_only": True,
            "symbol": symbol, "timeframe": "1m",
            "count": len(candles), "is_complete": missing == 0,
            "missing_count": missing, "candles": candles}


class HyperliquidPublicDataClient:
    def __init__(self, info_url: str = DEFAULT_INFO_URL, timeout_seconds: float = 8.0):
        self.info_url = validate_public_info_url(info_url)
        self.timeout_seconds = float(timeout_seconds)

    async def _post(self, payload: dict) -> Any:
        if not isinstance(payload, dict) or payload.get("type") not in PUBLIC_REQUEST_TYPES:
            raise ValueError("non-public Hyperliquid request rejected")
        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            response = await client.post(self.info_url, json=payload)
            response.raise_for_status()
            return response.json()

    async def markets(self) -> list[dict]:
        rows = normalize_markets(await self._post({"type": "metaAndAssetCtxs"}))
        if not rows:
            raise ValueError("empty Hyperliquid public market catalogue")
        return rows

    async def snapshot(self, symbol: str, levels: int = 5, trades_limit: int = 200) -> dict:
        symbol = normalize_symbol(symbol)
        markets, book, trades = await asyncio.gather(
            self.markets(),
            self._post({"type": "l2Book", "coin": symbol, "nSigFigs": 5}),
            self._post({"type": "recentTrades", "coin": symbol}),
        )
        context = next((row for row in markets if row["symbol"] == symbol), None)
        if context is None:
            raise LookupError("Hyperliquid symbol not found")
        return {"venue": "hyperliquid", "public_data_only": True, "symbol": symbol,
                "context": context, "book": normalize_l2(book, levels),
                "trades": normalize_trades(trades, trades_limit)}

    async def candles(self, symbol: str, limit: int = 120, end_ms: int | None = None) -> dict:
        symbol = normalize_symbol(symbol)
        end_ms = int(end_ms if end_ms is not None else time.time() * 1000)
        start_ms = end_ms - (limit + 2) * 60_000
        payload = {"type": "candleSnapshot", "req": {"coin": symbol, "interval": "1m",
                                                          "startTime": start_ms, "endTime": end_ms}}
        return normalize_candles(await self._post(payload), symbol, limit, end_ms)
