"""Resource-bounded Hyperliquid public WebSocket aggregation.

Only public market-data subscriptions are accepted.  Raw messages are never
persisted: books and trades are collapsed into bounded ten-second windows.
"""

from __future__ import annotations

from collections import deque
import asyncio
from datetime import datetime, timezone
import json
import math
import shutil
import time
from typing import Any
from urllib.parse import urlsplit

from application.services.hyperliquid_public_data import normalize_l2, normalize_symbol


DEFAULT_WS_URL = "wss://api.hyperliquid.xyz/ws"
PUBLIC_CHANNELS = frozenset({"l2Book", "trades", "activeAssetCtx"})


def validate_public_ws_url(url: str) -> str:
    parsed = urlsplit(str(url or ""))
    if (parsed.scheme != "wss" or parsed.username or parsed.password or parsed.query
            or parsed.fragment or parsed.hostname != "api.hyperliquid.xyz"
            or parsed.port not in (None, 443) or parsed.path.rstrip("/") != "/ws"):
        raise ValueError("Hyperliquid stream URL must be the official public wss endpoint")
    return str(url).rstrip("/")


def _finite(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


class HyperliquidWindowAggregator:
    """Aggregate public WS events without retaining raw messages."""

    def __init__(self, symbols: list[str], window_seconds: int = 10,
                 max_symbols: int = 6, max_windows: int = 40_000):
        clean = tuple(dict.fromkeys(normalize_symbol(symbol) for symbol in symbols))
        if not clean or len(clean) > max_symbols:
            raise ValueError(f"Hyperliquid stream requires 1..{max_symbols} unique symbols")
        if window_seconds < 5 or max_windows < len(clean):
            raise ValueError("invalid Hyperliquid aggregation bounds")
        self.symbols = clean
        self.window_ms = int(window_seconds * 1000)
        self.windows: deque[dict] = deque(maxlen=int(max_windows))
        self.current: dict[str, dict] = {}
        self.messages = 0
        self.invalid_messages = 0
        self.dropped_gaps = 0

    def subscriptions(self) -> list[dict]:
        return [{"method": "subscribe", "subscription": {"type": channel, "coin": symbol}}
                for symbol in self.symbols for channel in sorted(PUBLIC_CHANNELS)]

    def _window(self, symbol: str, observed_ms: int) -> dict:
        start = observed_ms - observed_ms % self.window_ms
        previous = self.current.get(symbol)
        if previous is not None and previous["window_start_ms"] != start:
            if start > previous["window_start_ms"] + self.window_ms:
                self.dropped_gaps += max(1, (start - previous["window_start_ms"]) // self.window_ms - 1)
                previous["gap_after"] = True
            self.windows.append(dict(previous))
            previous = None
        if previous is None:
            previous = {"venue": "hyperliquid", "public_data_only": True, "symbol": symbol,
                        "window_start_ms": start, "window_end_ms": start + self.window_ms,
                        "messages": 0, "book_updates": 0, "trade_count": 0,
                        "buy_notional": 0.0, "sell_notional": 0.0, "trade_volume": 0.0,
                        "best_bid": None, "best_ask": None, "mid": None,
                        "mid_min": None, "mid_max": None, "spread_bps": None,
                        "bid_depth_5": 0.0, "ask_depth_5": 0.0, "imbalance_5": 0.0,
                        "funding": None, "open_interest": None, "gap_after": False}
            self.current[symbol] = previous
        return previous

    def feed(self, message: dict | str, observed_ms: int | None = None) -> bool:
        try:
            payload = json.loads(message) if isinstance(message, str) else message
            if not isinstance(payload, dict) or payload.get("channel") not in PUBLIC_CHANNELS:
                return False
            channel, data = payload["channel"], payload.get("data")
            symbol_value = (data.get("coin") if isinstance(data, dict) else
                            data[0].get("coin") if channel == "trades" and isinstance(data, list)
                            and data and isinstance(data[0], dict) else None)
            symbol = normalize_symbol(symbol_value)
            if symbol not in self.symbols:
                return False
            observed_ms = int(observed_ms if observed_ms is not None else time.time() * 1000)
            row = self._window(symbol, observed_ms)
            row["messages"] += 1
            if channel == "l2Book":
                book = normalize_l2(data, levels=5)
                row.update({key: book[key] for key in ("best_bid", "best_ask", "mid", "spread_bps")})
                bid_depth = sum(level["size"] for level in book["bids"])
                ask_depth = sum(level["size"] for level in book["asks"])
                row["bid_depth_5"], row["ask_depth_5"] = bid_depth, ask_depth
                row["imbalance_5"] = ((bid_depth - ask_depth) / (bid_depth + ask_depth)
                                      if bid_depth + ask_depth else 0.0)
                row["book_updates"] += 1
                row["mid_min"] = book["mid"] if row["mid_min"] is None else min(row["mid_min"], book["mid"])
                row["mid_max"] = book["mid"] if row["mid_max"] is None else max(row["mid_max"], book["mid"])
            elif channel == "trades":
                trades = data if isinstance(data, list) else []
                for trade in trades:
                    if not isinstance(trade, dict) or normalize_symbol(trade.get("coin")) != symbol:
                        continue
                    price, size = _finite(trade.get("px")), _finite(trade.get("sz"))
                    if price is None or size is None or price <= 0 or size < 0 or trade.get("side") not in ("A", "B"):
                        continue
                    notional = price * size
                    row["trade_count"] += 1
                    row["trade_volume"] += size
                    row["buy_notional" if trade["side"] == "B" else "sell_notional"] += notional
            else:
                context = data.get("ctx") if isinstance(data, dict) else None
                if isinstance(context, dict):
                    row["funding"] = _finite(context.get("funding"))
                    row["open_interest"] = _finite(context.get("openInterest"))
            self.messages += 1
            return True
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            self.invalid_messages += 1
            return False

    def snapshot(self, limit: int = 100) -> dict:
        limit = max(1, min(int(limit), 1000))
        rows = list(self.windows)[-limit:]
        rows.extend(dict(row) for row in self.current.values())
        return {"venue": "hyperliquid", "public_data_only": True, "raw_retained": False,
                "symbols": list(self.symbols), "window_seconds": self.window_ms // 1000,
                "messages": self.messages, "invalid_messages": self.invalid_messages,
                "dropped_gaps": self.dropped_gaps, "retained_windows": len(self.windows),
                "windows": rows[-limit:]}


def disk_gate(path: str, minimum_free_bytes: int = 2_684_354_560) -> dict:
    usage = shutil.disk_usage(path)
    return {"path": path, "free_bytes": usage.free, "minimum_free_bytes": int(minimum_free_bytes),
            "ok": usage.free >= int(minimum_free_bytes)}


class HyperliquidPublicStreamClient:
    """One bounded, public-only WebSocket connection with resource shedding."""

    def __init__(self, symbols: list[str], *, ws_url: str = DEFAULT_WS_URL,
                 disk_path: str = "/datafiles", minimum_free_bytes: int = 2_684_354_560,
                 max_cpu_pct: float = 5.0):
        self.ws_url = validate_public_ws_url(ws_url)
        self.aggregate = HyperliquidWindowAggregator(symbols)
        self.disk_path = disk_path
        self.minimum_free_bytes = int(minimum_free_bytes)
        self.max_cpu_pct = float(max_cpu_pct)
        if not 0 < self.max_cpu_pct <= 25:
            raise ValueError("invalid Hyperliquid stream CPU limit")
        self.running = False
        self.connected = False
        self.last_success_at: str | None = None
        self.last_error: str | None = None
        self.reconnects = 0
        self.resource_sheds = 0
        self._stop = False

    def stop(self) -> None:
        self._stop = True

    def status(self, limit: int = 100) -> dict:
        return {**self.aggregate.snapshot(limit), "running": self.running,
                "connected": self.connected, "last_success_at": self.last_success_at,
                "last_error": self.last_error, "reconnects": self.reconnects,
                "resource_sheds": self.resource_sheds,
                "disk": disk_gate(self.disk_path, self.minimum_free_bytes),
                "max_cpu_pct": self.max_cpu_pct}

    async def run(self) -> None:
        import websockets

        self._stop = False
        self.running = True
        backoff = 1.0
        try:
            while not self._stop:
                gate = disk_gate(self.disk_path, self.minimum_free_bytes)
                if not gate["ok"]:
                    self.resource_sheds += 1
                    self.last_error = "disk_resource_veto"
                    await asyncio.sleep(60)
                    continue
                try:
                    async with websockets.connect(
                        self.ws_url, ping_interval=20, ping_timeout=20,
                        close_timeout=5, max_queue=128,
                    ) as socket:
                        self.connected = True
                        self.last_error = None
                        for subscription in self.aggregate.subscriptions():
                            await socket.send(json.dumps(subscription, separators=(",", ":")))
                        backoff = 1.0
                        sample_started = time.monotonic()
                        handler_cpu = 0.0
                        last_resource_check = sample_started
                        async for message in socket:
                            if self._stop:
                                break
                            cpu_started = time.process_time()
                            accepted = self.aggregate.feed(message)
                            handler_cpu += time.process_time() - cpu_started
                            now = time.monotonic()
                            if accepted:
                                self.last_success_at = datetime.now(timezone.utc).isoformat()
                            if now - last_resource_check >= 10:
                                last_resource_check = now
                                if not disk_gate(self.disk_path, self.minimum_free_bytes)["ok"]:
                                    self.resource_sheds += 1
                                    self.last_error = "disk_resource_veto"
                                    break
                            elapsed = now - sample_started
                            if elapsed >= 60:
                                cpu_pct = handler_cpu / elapsed * 100
                                if cpu_pct > self.max_cpu_pct:
                                    self.resource_sheds += 1
                                    self.last_error = f"cpu_resource_veto:{cpu_pct:.3f}"
                                    break
                                sample_started, handler_cpu = now, 0.0
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.last_error = f"stream:{type(exc).__name__}:{exc}"
                finally:
                    self.connected = False
                if not self._stop:
                    self.reconnects += 1
                    await asyncio.sleep(backoff)
                    backoff = min(30.0, backoff * 2)
        finally:
            self.connected = False
            self.running = False
