from datetime import datetime, timezone

from apps.realtime_datalayer.instrument_resolver import resolve_instrument
from apps.realtime_datalayer.market_hours.engine import get_market_state_ny


CRYPTO = ("XRPUSD", "BNBUSD", "ADAUSD", "LINKUSD", "TRXUSD", "HYPEUSD")
FOREX = ("AUDUSD", "NZDUSD", "USDCAD", "USDCHF", "USDMXN")
CRYPTO_BETA_STOCKS = ("COINUSD", "MSTRUSD")


def test_expanded_symbols_resolve_to_exact_ostium_assets():
    for symbol in CRYPTO + FOREX:
        resolved = resolve_instrument(symbol)
        assert resolved["ostium_asset"] == symbol
        assert resolved["kind"] == "perp"


def test_new_crypto_is_continuously_ingestable():
    weekend = datetime(2026, 8, 16, 12, 0, tzinfo=timezone.utc)
    for symbol in CRYPTO:
        state = get_market_state_ny(symbol, weekend)
        assert state.state == "unknown"
        assert state.reason == "unknown"


def test_new_forex_uses_24_5_market_hours():
    sunday_before_open = datetime(2026, 8, 16, 20, 0, tzinfo=timezone.utc)
    monday = datetime(2026, 8, 17, 12, 0, tzinfo=timezone.utc)
    for symbol in FOREX:
        assert get_market_state_ny(symbol, sunday_before_open).state == "closed"
        assert get_market_state_ny(symbol, monday).state == "open"


def test_crypto_beta_stocks_resolve_and_use_us_session():
    weekend = datetime(2026, 8, 16, 12, 0, tzinfo=timezone.utc)
    monday_cash = datetime(2026, 8, 17, 15, 0, tzinfo=timezone.utc)
    for symbol in CRYPTO_BETA_STOCKS:
        assert resolve_instrument(symbol)["ostium_asset"] == symbol
        assert get_market_state_ny(symbol, weekend).state == "closed"
        assert get_market_state_ny(symbol, monday_cash).state == "open"
