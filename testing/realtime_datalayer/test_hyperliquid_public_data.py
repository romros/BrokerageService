"""Hyperliquid public, data-only contract for the realtime role."""

import asyncio
import os
import sys
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from application.services.hyperliquid_public_data import (
    HyperliquidPublicDataClient,
    normalize_candles,
    normalize_l2,
    normalize_markets,
    normalize_trades,
)
from application.services.hyperliquid_public_stream import (
    APPLICATION_PING_SECONDS,
    HyperliquidPublicStreamClient,
    HyperliquidWindowAggregator,
    validate_public_ws_url,
)


def test_hyperliquid_application_heartbeat_is_public_ping_only(monkeypatch, tmp_path):
    sent = []

    class Socket:
        async def send(self, message):
            sent.append(message)

    client = HyperliquidPublicStreamClient(["BTC"], disk_path=str(tmp_path),
                                           minimum_free_bytes=1)
    client.connected = True

    async def immediate_sleep(_seconds):
        client._stop = True

    monkeypatch.setattr(asyncio, "sleep", immediate_sleep)
    asyncio.run(client._application_heartbeat(Socket()))
    assert APPLICATION_PING_SECONDS == 30.0
    assert sent == []


def test_hyperliquid_application_heartbeat_sends_exact_ping(monkeypatch, tmp_path):
    sent = []

    class Socket:
        async def send(self, message):
            sent.append(message)
            client._stop = True

    client = HyperliquidPublicStreamClient(["BTC"], disk_path=str(tmp_path),
                                           minimum_free_bytes=1)
    client.connected = True

    async def immediate_sleep(_seconds):
        return None

    monkeypatch.setattr(asyncio, "sleep", immediate_sleep)
    asyncio.run(client._application_heartbeat(Socket()))
    assert sent == ['{"method":"ping"}']


class FakeHyperliquid:
    async def markets(self):
        return [{"symbol": "BTC", "mark": 100.0, "mid": 100.0, "oracle": 100.0,
                 "funding": 0.0, "open_interest": 10.0, "day_notional_volume": 1_000_000.0,
                 "max_leverage": 40.0, "size_decimals": 5}]

    async def snapshot(self, symbol, levels=5, trades_limit=200):
        if symbol != "BTC":
            raise LookupError("Hyperliquid symbol not found")
        return {"venue": "hyperliquid", "public_data_only": True, "symbol": symbol,
                "context": (await self.markets())[0],
                "book": {"bids": [{"price": 99.9, "size": 1}],
                         "asks": [{"price": 100.1, "size": 1}], "best_bid": 99.9,
                         "best_ask": 100.1, "mid": 100.0, "spread_bps": 20.0,
                         "exchange_ts_ms": 1},
                "trades": []}

    async def candles(self, symbol, limit=120):
        return {"venue": "hyperliquid", "public_data_only": True,
                "symbol": symbol, "timeframe": "1m",
                "count": 1, "is_complete": True, "missing_count": 0,
                "candles": [{"ts": 60, "open": 100, "high": 101, "low": 99,
                             "close": 100.5, "volume": 5}]}


def test_hyperliquid_normalizers_are_strict_and_closed_candle_only():
    markets = normalize_markets([
        {"universe": [{"name": "BTC", "maxLeverage": 40, "szDecimals": 5}]},
        [{"markPx": "100", "midPx": "100.1", "oraclePx": "99.9", "funding": ".0001",
          "openInterest": "12", "dayNtlVlm": "5000000"}],
    ])
    assert markets[0]["symbol"] == "BTC" and markets[0]["max_leverage"] == 40
    book = normalize_l2({"time": 123, "levels": [
        [{"px": "100", "sz": "2", "n": 1}], [{"px": "101", "sz": "1", "n": 2}],
    ]})
    assert book["best_bid"] == 100 and book["best_ask"] == 101 and book["spread_bps"] > 0
    trades = normalize_trades([
        {"tid": 1, "time": 10, "side": "B", "px": "100", "sz": "2"},
        {"tid": 1, "time": 10, "side": "B", "px": "100", "sz": "2"},
        {"tid": 2, "time": 11, "side": "A", "px": "101", "sz": "1"},
    ])
    assert [(row["side"], row["notional"]) for row in trades] == [("buy", 200), ("sell", 101)]
    candles = normalize_candles([
        {"t": 60_000, "o": "100", "h": "101", "l": "99", "c": "100.5", "v": "5"},
        {"t": 120_000, "o": "100.5", "h": "102", "l": "100", "c": "101", "v": "4"},
    ], "BTC", 10, now_ms=150_000)
    assert candles["count"] == 1 and candles["candles"][0]["ts"] == 60


def test_hyperliquid_client_rejects_credentials_and_non_data_requests():
    for url in ("http://api.hyperliquid.xyz/info", "https://user:secret@api.hyperliquid.xyz/info",
                "https://api.hyperliquid.xyz/exchange", "https://example.com/info"):
        try:
            HyperliquidPublicDataClient(url)
            raise AssertionError(f"unsafe URL accepted: {url}")
        except ValueError:
            pass
    client = HyperliquidPublicDataClient()
    try:
        asyncio.run(client._post({"type": "order", "coin": "BTC"}))
        raise AssertionError("non-public request accepted")
    except ValueError as exc:
        assert "non-public" in str(exc)


def test_hyperliquid_ws_aggregates_without_retaining_raw_messages():
    aggregate = HyperliquidWindowAggregator(["BTC"], window_seconds=10, max_windows=3)
    assert len(aggregate.subscriptions()) == 3
    assert aggregate.feed({"channel": "l2Book", "data": {"coin": "BTC", "time": 1,
        "levels": [[{"px": "100", "sz": "2", "n": 1}],
                   [{"px": "101", "sz": "1", "n": 1}]]}}, observed_ms=10_001)
    assert aggregate.feed({"channel": "trades", "data": [
        {"coin": "BTC", "side": "B", "px": "100.5", "sz": "2", "time": 10_002},
        {"coin": "BTC", "side": "A", "px": "100.4", "sz": "1", "time": 10_003},
    ]}, observed_ms=10_003)
    assert aggregate.feed({"channel": "activeAssetCtx", "data": {"coin": "BTC",
        "ctx": {"funding": ".0001", "openInterest": "12"}}}, observed_ms=10_004)
    current = aggregate.snapshot()["windows"][0]
    assert current["book_updates"] == 1 and current["trade_count"] == 2
    assert (current["bid_depth_5"], current["ask_depth_5"], current["imbalance_5"]) == (2, 1, 1 / 3)
    assert current["buy_notional"] == 201 and current["sell_notional"] == 100.4
    assert current["funding"] == .0001 and current["open_interest"] == 12
    assert "levels" not in current and "trades" not in current


def test_hyperliquid_ws_bounds_symbols_windows_and_marks_gaps():
    for unsafe in ("ws://api.hyperliquid.xyz/ws", "wss://user:x@api.hyperliquid.xyz/ws",
                   "wss://example.com/ws", "wss://api.hyperliquid.xyz/exchange"):
        try:
            validate_public_ws_url(unsafe)
            raise AssertionError(f"unsafe websocket accepted: {unsafe}")
        except ValueError:
            pass
    assert validate_public_ws_url("wss://api.hyperliquid.xyz/ws").startswith("wss://")
    try:
        HyperliquidWindowAggregator([str(index) for index in range(7)])
        raise AssertionError("more than six symbols accepted")
    except ValueError:
        pass
    aggregate = HyperliquidWindowAggregator(["BTC"], max_windows=1)
    book = lambda ts: {"channel": "l2Book", "data": {"coin": "BTC", "time": ts,
        "levels": [[{"px": "100", "sz": "1", "n": 1}],
                   [{"px": "101", "sz": "1", "n": 1}]]}}
    assert aggregate.feed(book(1), observed_ms=1)
    assert aggregate.feed(book(30_001), observed_ms=30_001)
    assert aggregate.snapshot()["dropped_gaps"] == 2
    assert aggregate.snapshot()["lifetime_dropped_gaps"] == 2
    assert not aggregate.snapshot()["continuity_ok"]
    assert aggregate.snapshot()["current_epoch_gap_count"] == 1
    assert aggregate.snapshot()["retained_windows"] == 1
    assert not aggregate.feed({"channel": "orders", "data": {}}, observed_ms=40_000)


def test_ws_continuity_epoch_recovers_and_disconnect_clears_pending() -> None:
    aggregate = HyperliquidWindowAggregator(["BTC"], window_seconds=10, max_windows=10)
    book = lambda ts: {"channel": "l2Book", "data": {"coin": "BTC", "time": ts,
        "levels": [[{"px": "100", "sz": "3", "n": 1},
                    {"px": "99.99", "sz": "100", "n": 1}],
                   [{"px": "100.02", "sz": "1", "n": 1}]]}}
    assert aggregate.feed(book(1), observed_ms=1)
    assert aggregate.feed(book(10_001), observed_ms=10_001)
    assert aggregate.snapshot()["continuity_ok"]
    first_epoch = aggregate.snapshot()["source_epoch_ms"]["BTC"]

    aggregate.break_continuity("transport_disconnect")
    broken = aggregate.snapshot()
    assert not broken["continuity_ok"]
    assert broken["source_epoch_ms"] == {}
    assert broken["current_epoch_gap_count"] == 1
    assert broken["windows"][-1]["causal_invalid_reason"] == "transport_disconnect"

    assert aggregate.feed(book(20_001), observed_ms=20_001)
    assert aggregate.feed(book(30_001), observed_ms=30_001)
    recovered = aggregate.snapshot()
    assert recovered["continuity_ok"]
    assert recovered["current_epoch_gap_count"] == 0
    assert recovered["source_epoch_ms"]["BTC"] > first_epoch


def test_stream_current_resource_health_is_not_the_lifetime_shed_counter(tmp_path) -> None:
    client = HyperliquidPublicStreamClient(["BTC"], disk_path=str(tmp_path),
                                           minimum_free_bytes=1)
    client.running = True
    client.connected = True
    book = lambda ts: {"channel": "l2Book", "data": {"coin": "BTC", "time": ts,
        "levels": [[{"px": "100", "sz": "1", "n": 1}],
                   [{"px": "101", "sz": "1", "n": 1}]]}}
    client.aggregate.feed(book(1), observed_ms=1)
    client.aggregate.feed(book(10_001), observed_ms=10_001)
    client.resource_sheds = 7
    client.last_handler_cpu_pct = 1.25
    client._record_disconnect("stream:ConnectionClosedError:test")
    client.last_error = None
    status = client.status()
    assert status["resource_sheds"] == 7
    assert status["last_handler_cpu_pct"] == 1.25
    assert status["max_cpu_pct"] == 5.0
    assert status["last_disconnect_reason"] == "stream:ConnectionClosedError:test"
    assert status["last_disconnect_at"] is not None
    assert status["current_resource_ok"] is True
    client.last_error = "cpu_resource_veto:6.0"
    assert client.status()["current_resource_ok"] is False


def _causal_long_pending() -> HyperliquidWindowAggregator:
    aggregate = HyperliquidWindowAggregator(["BTC"], window_seconds=10, max_windows=3)
    book = {"channel": "l2Book", "data": {"coin": "BTC", "time": 1,
        "levels": [[{"px": "100", "sz": "3", "n": 1},
                    {"px": "99.99", "sz": "100", "n": 1}],
                   [{"px": "100.02", "sz": "1", "n": 1}]]}}
    assert aggregate.feed(book, observed_ms=1)
    assert aggregate.feed({"channel": "trades", "data": [
        {"coin": "BTC", "side": "B", "px": "100.02", "sz": "1", "time": 2},
    ]}, observed_ms=2)
    next_book = {"channel": "l2Book", "data": {"coin": "BTC", "time": 10_001,
        "levels": [[{"px": "100", "sz": "2", "n": 1}],
                   [{"px": "100.02", "sz": "2", "n": 1}]]}}
    assert aggregate.feed(next_book, observed_ms=10_001)
    row = aggregate.snapshot()["windows"][-1]
    assert row["pending_side"] == "long" and row["pending_quote_px"] == 100
    assert row["pending_queue_notional"] == 300
    prior = aggregate.snapshot()["windows"][-2]
    assert prior["bid_depth_5"] == 103 and prior["bid_quote_size"] == 3
    assert row["pending_signal_ms"] == 10_000
    return aggregate


def test_hyperliquid_causal_maker_ignores_flow_before_signal_and_price_not_through():
    before = _causal_long_pending()
    assert before.feed({"channel": "trades", "data": [
        {"coin": "BTC", "side": "A", "px": "100", "sz": "2", "time": 9_999},
    ]}, observed_ms=10_002)
    row = before.snapshot()["windows"][-1]
    assert row["causal_fill_valid"] and row["causal_invalid_reason"] is None
    assert row["causal_fill_notional"] == 0 and row["causal_touch_ms"] is None

    not_through = _causal_long_pending()
    assert not_through.feed({"channel": "trades", "data": [
        {"coin": "BTC", "side": "A", "px": "100.01", "sz": "2", "time": 10_003},
    ]}, observed_ms=10_003)
    row = not_through.snapshot()["windows"][-1]
    assert row["causal_fill_valid"] and row["causal_fill_notional"] == 0
    assert row["causal_touch_ms"] is None


def test_hyperliquid_causal_maker_counts_only_ordered_opposing_trade_through_quote():
    aggregate = _causal_long_pending()
    assert aggregate.feed({"channel": "trades", "data": [
        {"coin": "BTC", "side": "A", "px": "99.99", "sz": "2", "time": 10_004},
    ]}, observed_ms=10_004)
    row = aggregate.snapshot()["windows"][-1]
    assert row["causal_fill_valid"] and row["causal_touch_ms"] == 10_004
    assert row["causal_fill_notional"] == 199.98


def test_hyperliquid_causal_maker_ignores_duplicate_and_rejects_reordered_timestamp():
    aggregate = _causal_long_pending()
    assert aggregate.feed({"channel": "trades", "data": [
        {"coin": "BTC", "side": "A", "px": "100", "sz": "1", "time": 10_004},
        {"coin": "BTC", "side": "A", "px": "100", "sz": "1", "time": 10_004},
    ]}, observed_ms=10_004)
    row = aggregate.snapshot()["windows"][-1]
    assert row["causal_fill_valid"] and row["causal_fill_notional"] == 100
    assert row["causal_touch_ms"] == 10_004

    assert aggregate.feed({"channel": "trades", "data": [
        {"coin": "BTC", "side": "A", "px": "100", "sz": "1", "time": 10_003},
    ]}, observed_ms=10_005)
    row = aggregate.snapshot()["windows"][-1]
    assert not row["causal_fill_valid"]
    assert row["causal_invalid_reason"] == "reordered_trade_ts"
    assert row["causal_fill_notional"] == 0 and row["causal_touch_ms"] is None


def test_hyperliquid_causal_maker_orders_exchange_timestamps_inside_one_batch():
    aggregate = _causal_long_pending()
    assert aggregate.feed({"channel": "trades", "data": [
        {"coin": "BTC", "side": "A", "px": "100", "sz": "1", "time": 10_006},
        {"coin": "BTC", "side": "A", "px": "100", "sz": "2", "time": 10_004},
        {"coin": "BTC", "side": "A", "px": "100", "sz": "1", "time": 10_005},
    ]}, observed_ms=10_006)
    row = aggregate.snapshot()["windows"][-1]
    assert row["causal_fill_valid"] and row["causal_invalid_reason"] is None
    assert row["causal_touch_ms"] == 10_004
    assert row["causal_last_trade_ms"] == 10_006
    assert row["causal_fill_notional"] == 400


def test_hyperliquid_causal_maker_gap_invalidates_signal_and_starts_new_epoch():
    aggregate = HyperliquidWindowAggregator(["BTC"], window_seconds=10, max_windows=3)
    book = {"channel": "l2Book", "data": {"coin": "BTC", "time": 1,
        "levels": [[{"px": "100", "sz": "3", "n": 1}],
                   [{"px": "100.02", "sz": "1", "n": 1}]]}}
    assert aggregate.feed(book, observed_ms=1)
    assert aggregate.feed({"channel": "trades", "data": [
        {"coin": "BTC", "side": "B", "px": "100.02", "sz": "1", "time": 2},
    ]}, observed_ms=2)
    assert aggregate.feed(book, observed_ms=30_001)
    snapshot = aggregate.snapshot()
    prior, current = snapshot["windows"][-2:]
    assert prior["gap_after"] and not prior["causal_fill_valid"]
    assert current["pending_side"] is None
    assert current["source_epoch_ms"] == 30_000


def test_realtime_hyperliquid_api_is_get_only_and_venue_isolated():
    from application.app_factory import create_app

    with tempfile.TemporaryDirectory() as tmp:
        previous = {key: os.environ.get(key) for key in
                    ("REALTIME_DATALAYER_ROOT", "DATA_LAYER_ENABLED", "OSTIUM_ENABLED")}
        os.environ.update({"REALTIME_DATALAYER_ROOT": tmp, "DATA_LAYER_ENABLED": "0", "OSTIUM_ENABLED": "0"})
        try:
            app = create_app(role="realtime_datalayer")
            app.state.hyperliquid_public_client = FakeHyperliquid()
            with TestClient(app) as client:
                venues = client.get("/venues")
                symbols = client.get("/venues/hyperliquid/symbols")
                snapshot = client.get("/venues/hyperliquid/snapshot/BTC")
                candles = client.get("/venues/hyperliquid/ohlcv/BTC?tf=1m&limit=10")
                stream = client.get("/venues/hyperliquid/stream")
                invalid = client.get("/venues/hyperliquid/snapshot/BTC%2FUSD")
                write_attempt = client.post("/venues/hyperliquid/snapshot/BTC", json={})
            assert venues.status_code == 200
            assert {row["venue"] for row in venues.json()["venues"]} == {"ostium", "hyperliquid"}
            assert symbols.json()["markets"][0]["symbol"] == "BTC"
            assert snapshot.json()["public_data_only"] is True
            assert candles.json()["venue"] == "hyperliquid"
            assert stream.status_code == 200 and stream.json()["enabled"] is False
            assert invalid.status_code in (404, 422)
            assert write_attempt.status_code == 405
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


def main() -> int:
    test_hyperliquid_normalizers_are_strict_and_closed_candle_only()
    test_hyperliquid_client_rejects_credentials_and_non_data_requests()
    test_hyperliquid_ws_aggregates_without_retaining_raw_messages()
    test_hyperliquid_ws_bounds_symbols_windows_and_marks_gaps()
    test_realtime_hyperliquid_api_is_get_only_and_venue_isolated()
    print("OK test_hyperliquid_public_data")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
