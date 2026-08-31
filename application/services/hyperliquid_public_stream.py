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
CAUSAL_MAKER_SOURCE_METHOD = "hl_public_ws_10s_causal_l1_maker_v3"
APPLICATION_PING_SECONDS = 30.0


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
        self.source_epoch_ms: dict[str, int] = {}
        self.continuity_generation = 0
        self.epoch_ready_symbols: set[str] = set()
        self.current_epoch_gap_count = 0

    def break_continuity(self, reason: str) -> None:
        """Close the current evidence epoch after any transport discontinuity."""
        for row in self.current.values():
            row["gap_after"] = True
            row["causal_fill_valid"] = False
            row["causal_invalid_reason"] = reason
            self.windows.append(dict(row))
        self.current.clear()
        self.source_epoch_ms.clear()
        self.epoch_ready_symbols.clear()
        self.continuity_generation += 1
        self.current_epoch_gap_count = 1

    @staticmethod
    def _pending_from(previous: dict) -> dict:
        """Freeze a signal at rollover; later messages cannot change its terms."""
        book = float(previous.get("imbalance_5") or 0)
        total = float(previous.get("buy_notional") or 0) + float(previous.get("sell_notional") or 0)
        flow = ((float(previous.get("buy_notional") or 0)
                 - float(previous.get("sell_notional") or 0)) / total if total else 0.0)
        spread = previous.get("spread_bps")
        side = ("long" if book >= .35 and flow >= .20 else
                "short" if book <= -.35 and flow <= -.20 else None)
        if (side is None or spread is None or float(spread) > 3.0
                or previous.get("gap_after")):
            return {}
        quote = float(previous["best_bid" if side == "long" else "best_ask"])
        depth = float(previous["bid_quote_size" if side == "long" else "ask_quote_size"])
        return {"pending_side": side, "pending_quote_px": quote,
                "pending_queue_notional": depth * quote,
                "pending_signal_ms": int(previous["window_end_ms"])}

    def subscriptions(self) -> list[dict]:
        return [{"method": "subscribe", "subscription": {"type": channel, "coin": symbol}}
                for symbol in self.symbols for channel in sorted(PUBLIC_CHANNELS)]

    def _window(self, symbol: str, observed_ms: int) -> dict:
        start = observed_ms - observed_ms % self.window_ms
        previous = self.current.get(symbol)
        pending = {}
        if previous is not None and start < previous["window_start_ms"]:
            raise ValueError("reordered observed window")
        if previous is not None and previous["window_start_ms"] != start:
            contiguous = start == previous["window_start_ms"] + self.window_ms
            if not contiguous:
                self.dropped_gaps += max(1, (start - previous["window_start_ms"]) // self.window_ms - 1)
                previous["gap_after"] = True
                previous["causal_fill_valid"] = False
                previous["causal_invalid_reason"] = "window_gap"
                self.source_epoch_ms[symbol] = start
                self.epoch_ready_symbols.discard(symbol)
                self.current_epoch_gap_count = 1
            else:
                pending = self._pending_from(previous)
                if (previous.get("book_updates", 0) > 0 and previous.get("best_bid")
                        and previous.get("best_ask") and not previous.get("gap_after")):
                    self.epoch_ready_symbols.add(symbol)
            self.windows.append(dict(previous))
            previous = None
        if previous is None:
            self.source_epoch_ms.setdefault(symbol, start)
            previous = {"venue": "hyperliquid", "public_data_only": True, "symbol": symbol,
                        "window_start_ms": start, "window_end_ms": start + self.window_ms,
                        "messages": 0, "book_updates": 0, "trade_count": 0,
                        "buy_notional": 0.0, "sell_notional": 0.0, "trade_volume": 0.0,
                        "best_bid": None, "best_ask": None, "mid": None,
                        "mid_min": None, "mid_max": None, "spread_bps": None,
                        "bid_depth_5": 0.0, "ask_depth_5": 0.0, "imbalance_5": 0.0,
                        "bid_quote_size": 0.0, "ask_quote_size": 0.0,
                        "funding": None, "open_interest": None, "gap_after": False,
                        "source_method": CAUSAL_MAKER_SOURCE_METHOD,
                        "source_epoch_ms": self.source_epoch_ms[symbol],
                        "pending_side": None, "pending_quote_px": None,
                        "pending_queue_notional": 0.0, "pending_signal_ms": None,
                        "causal_touch_ms": None, "causal_fill_notional": 0.0,
                        "causal_last_trade_ms": None, "causal_fill_valid": True,
                        "causal_invalid_reason": None, **pending}
            self.current[symbol] = previous
        if set(self.symbols).issubset(self.epoch_ready_symbols):
            self.current_epoch_gap_count = 0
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
                row["bid_quote_size"] = float(book["bids"][0]["size"])
                row["ask_quote_size"] = float(book["asks"][0]["size"])
                row["imbalance_5"] = ((bid_depth - ask_depth) / (bid_depth + ask_depth)
                                      if bid_depth + ask_depth else 0.0)
                row["book_updates"] += 1
                row["mid_min"] = book["mid"] if row["mid_min"] is None else min(row["mid_min"], book["mid"])
                row["mid_max"] = book["mid"] if row["mid_max"] is None else max(row["mid_max"], book["mid"])
            elif channel == "trades":
                trades = data if isinstance(data, list) else []
                # Hyperliquid batches may be newest-first. Exchange timestamps
                # provide the causal order inside one received batch; sorting
                # here avoids falsely invalidating an otherwise ordered path.
                # A later batch carrying a timestamp older than the persisted
                # causal cursor still fails closed below.
                for trade in sorted(trades, key=lambda item: int(item.get("time") or 0)
                                    if isinstance(item, dict) else 0):
                    if not isinstance(trade, dict) or normalize_symbol(trade.get("coin")) != symbol:
                        continue
                    price, size = _finite(trade.get("px")), _finite(trade.get("sz"))
                    trade_ms = int(trade.get("time") or 0)
                    if price is None or size is None or price <= 0 or size < 0 or trade.get("side") not in ("A", "B"):
                        continue
                    notional = price * size
                    row["trade_count"] += 1
                    row["trade_volume"] += size
                    row["buy_notional" if trade["side"] == "B" else "sell_notional"] += notional
                    pending_side = row.get("pending_side")
                    if pending_side and row["causal_fill_valid"]:
                        # A late print from before the frozen signal cannot
                        # fill an order that did not yet exist. Ignore it; it
                        # contributes neither depletion nor causal cursor.
                        if trade_ms <= int(row["pending_signal_ms"]):
                            continue
                        last_ms = int(row.get("causal_last_trade_ms") or row["pending_signal_ms"])
                        if trade_ms < last_ms or trade_ms > int(row["window_end_ms"]):
                            row["causal_fill_valid"] = False
                            row["causal_invalid_reason"] = (
                                "trade_ts_after_window" if trade_ms > int(row["window_end_ms"])
                                else "reordered_trade_ts")
                            row["causal_fill_notional"] = 0.0
                            row["causal_touch_ms"] = None
                            continue
                        # Hyperliquid can batch several prints at one exchange
                        # millisecond. Their internal order is not identifiable,
                        # so ignore later equal-timestamp rows rather than using
                        # or allowing them to erase earlier causal evidence.
                        if trade_ms == last_ms:
                            continue
                        row["causal_last_trade_ms"] = trade_ms
                        opposite = trade["side"] == ("A" if pending_side == "long" else "B")
                        through = (price <= float(row["pending_quote_px"]) if pending_side == "long"
                                   else price >= float(row["pending_quote_px"]))
                        if opposite and through and trade_ms > int(row["pending_signal_ms"]):
                            if row["causal_touch_ms"] is None:
                                row["causal_touch_ms"] = trade_ms
                            row["causal_fill_notional"] += notional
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
        continuity_ok = (set(self.symbols).issubset(self.epoch_ready_symbols)
                         and self.current_epoch_gap_count == 0
                         and set(self.source_epoch_ms) == set(self.symbols))
        return {"venue": "hyperliquid", "public_data_only": True, "raw_retained": False,
                "source_method": CAUSAL_MAKER_SOURCE_METHOD,
                "source_epoch_ms": dict(self.source_epoch_ms),
                "continuity_generation": self.continuity_generation,
                "continuity_ok": continuity_ok,
                "current_epoch_gap_count": self.current_epoch_gap_count,
                "epoch_ready_symbols": sorted(self.epoch_ready_symbols),
                "symbols": list(self.symbols), "window_seconds": self.window_ms // 1000,
                "messages": self.messages, "invalid_messages": self.invalid_messages,
                "dropped_gaps": self.dropped_gaps,
                "lifetime_dropped_gaps": self.dropped_gaps,
                "retained_windows": len(self.windows),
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
        self.last_handler_cpu_pct: float | None = None
        self.last_disconnect_reason: str | None = None
        self.last_disconnect_at: str | None = None
        self._stop = False

    def stop(self) -> None:
        self._stop = True

    def status(self, limit: int = 100) -> dict:
        snapshot = self.aggregate.snapshot(limit)
        disk = disk_gate(self.disk_path, self.minimum_free_bytes)
        current_resource_ok = bool(self.connected and disk["ok"]
                                   and self.last_error is None)
        return {**snapshot, "continuity_ok": bool(self.connected and snapshot["continuity_ok"]),
                "current_resource_ok": current_resource_ok,
                "running": self.running,
                "connected": self.connected, "last_success_at": self.last_success_at,
                "last_error": self.last_error, "reconnects": self.reconnects,
                "resource_sheds": self.resource_sheds,
                "last_handler_cpu_pct": self.last_handler_cpu_pct,
                "last_disconnect_reason": self.last_disconnect_reason,
                "last_disconnect_at": self.last_disconnect_at,
                "disk": disk,
                "max_cpu_pct": self.max_cpu_pct}

    def _record_disconnect(self, reason: str) -> None:
        self.last_disconnect_reason = str(reason)[:500]
        self.last_disconnect_at = datetime.now(timezone.utc).isoformat()

    async def _application_heartbeat(self, socket: Any) -> None:
        """Keep the official public stream alive without adding data privileges."""
        while not self._stop and self.connected:
            await asyncio.sleep(APPLICATION_PING_SECONDS)
            if not self._stop and self.connected:
                await socket.send('{"method":"ping"}')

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
                        heartbeat = asyncio.create_task(self._application_heartbeat(socket))
                        backoff = 1.0
                        sample_started = time.monotonic()
                        handler_cpu = 0.0
                        last_resource_check = sample_started
                        try:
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
                                    self.last_handler_cpu_pct = cpu_pct
                                    if cpu_pct > self.max_cpu_pct:
                                        self.resource_sheds += 1
                                        self.last_error = f"cpu_resource_veto:{cpu_pct:.3f}"
                                        break
                                    sample_started, handler_cpu = now, 0.0
                        finally:
                            heartbeat.cancel()
                            try:
                                await heartbeat
                            except asyncio.CancelledError:
                                pass
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.last_error = f"stream:{type(exc).__name__}:{exc}"
                finally:
                    self.connected = False
                    if not self._stop:
                        reason = self.last_error or "stream_closed_without_error"
                        self._record_disconnect(reason)
                        self.aggregate.break_continuity(reason)
                if not self._stop:
                    self.reconnects += 1
                    await asyncio.sleep(backoff)
                    backoff = min(30.0, backoff * 2)
        finally:
            self.connected = False
            self.running = False
