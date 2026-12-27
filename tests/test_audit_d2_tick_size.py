"""Audit D2 tests: instrument tick_size normalization, validation, and integer-paise rounding."""

import json
import pytest

from backend.upstox import (
    DEFAULT_TICK_SIZE,
    MarketSettings,
    UpstoxMarket,
    normalize_tick_size,
    round_to_tick,
    validate_price_tick,
)


def _make_market(nse_rows, bse_rows=()):
    def fetch(url, params=None, token=None):
        if url.endswith("NSE.json.gz"):
            return json.dumps(list(nse_rows)).encode()
        if url.endswith("BSE.json.gz"):
            return json.dumps(list(bse_rows)).encode()
        return b"[]"

    return UpstoxMarket(fetch=fetch)


def test_normalize_tick_size_paise_rupee_and_invalid_defaults():
    # Upstox BOD master encodes ticks in paise (>= 1)
    assert normalize_tick_size(5) == (0.05, False)
    assert normalize_tick_size(5.0) == (0.05, False)
    assert normalize_tick_size(1) == (0.01, False)
    assert normalize_tick_size(1.0) == (0.01, False)
    assert normalize_tick_size(10.0) == (0.10, False)
    assert normalize_tick_size(50.0) == (0.50, False)
    assert normalize_tick_size(100.0) == (1.0, False)
    assert normalize_tick_size(500.0) == (5.0, False)

    # Pre-normalized rupee values (< 1)
    assert normalize_tick_size(0.05) == (0.05, False)
    assert normalize_tick_size(0.01) == (0.01, False)
    assert normalize_tick_size(0.10) == (0.10, False)
    assert normalize_tick_size("0.01") == (0.01, False)
    assert normalize_tick_size("0.05") == (0.05, False)

    # Missing or invalid values fall back to 0.05 with defaulted=True
    for bad in (None, "", 0, -5, -0.05, float("nan"), float("inf"), True, False, "abc", 0.005, 1.5, 10001):
        assert normalize_tick_size(bad) == (DEFAULT_TICK_SIZE, True), f"Expected default for {bad!r}"


def test_instrument_catalog_extracts_nse_and_bse_tick_sizes():
    nse_rows = [
        {
            "segment": "NSE_EQ",
            "instrument_type": "EQ",
            "trading_symbol": "INFY",
            "instrument_key": "NSE_EQ|INE009A01021",
            "tick_size": 0.05,
            "lot_size": 1,
        },
        {
            "segment": "NSE_EQ",
            "instrument_type": "EQ",
            "trading_symbol": "SUB100",
            "instrument_key": "NSE_EQ|INE000A01001",
            "tick_size": 0.01,
            "lot_size": 1,
        },
        {
            "segment": "NSE_EQ",
            "instrument_type": "EQ",
            "trading_symbol": "PAISE5",
            "instrument_key": "NSE_EQ|INE000A01002",
            "tick_size": 5.0,
            "lot_size": 1,
        },
        {
            "segment": "NSE_EQ",
            "instrument_type": "EQ",
            "trading_symbol": "PAISE1",
            "instrument_key": "NSE_EQ|INE000A01003",
            "tick_size": 1.0,
            "lot_size": 1,
        },
        {
            "segment": "NSE_EQ",
            "instrument_type": "EQ",
            "trading_symbol": "NOTICK",
            "instrument_key": "NSE_EQ|INE000A01004",
            "lot_size": 1,
        },
    ]
    bse_rows = [
        {
            "segment": "BSE_EQ",
            "instrument_type": "A",
            "trading_symbol": "BSEPENNY",
            "instrument_key": "BSE_EQ|INE999A01001",
            "tick_size": 0.01,
            "lot_size": 1,
        },
        {
            "segment": "BSE_EQ",
            "instrument_type": "B",
            "trading_symbol": "BSEPAISE1",
            "instrument_key": "BSE_EQ|INE999A01002",
            "tick_size": 1.0,
            "lot_size": 1,
        },
        {
            "segment": "BSE_EQ",
            "instrument_type": "A",
            "trading_symbol": "BSENOTICK",
            "instrument_key": "BSE_EQ|INE999A01003",
            "tick_size": None,
            "lot_size": 1,
        },
    ]
    market = _make_market(nse_rows, bse_rows)
    catalog = market.instrument_catalog(MarketSettings(exchange="BOTH"))

    assert catalog["INFY"]["tick_size"] == 0.05
    assert catalog["INFY"]["tick_size_defaulted"] is False

    assert catalog["SUB100"]["tick_size"] == 0.01
    assert catalog["SUB100"]["tick_size_defaulted"] is False

    assert catalog["PAISE5"]["tick_size"] == 0.05
    assert catalog["PAISE5"]["tick_size_defaulted"] is False

    assert catalog["PAISE1"]["tick_size"] == 0.01
    assert catalog["PAISE1"]["tick_size_defaulted"] is False

    assert catalog["NOTICK"]["tick_size"] == 0.05
    assert catalog["NOTICK"]["tick_size_defaulted"] is True

    assert catalog["BSE:BSEPENNY"]["tick_size"] == 0.01
    assert catalog["BSE:BSEPENNY"]["tick_size_defaulted"] is False

    assert catalog["BSE:BSEPAISE1"]["tick_size"] == 0.01
    assert catalog["BSE:BSEPAISE1"]["tick_size_defaulted"] is False

    assert catalog["BSE:BSENOTICK"]["tick_size"] == 0.05
    assert catalog["BSE:BSENOTICK"]["tick_size_defaulted"] is True


def test_validate_price_tick():
    assert validate_price_tick(10000, 0.05) == (True, None)
    assert validate_price_tick(10005, 0.05) == (True, None)
    assert validate_price_tick(10003, 0.01) == (True, None)
    assert validate_price_tick(1410, 0.10) == (True, None)
    assert validate_price_tick(100000, 1.0) == (True, None)

    ok, msg = validate_price_tick(10003, 0.05)
    assert ok is False
    assert msg is not None
    assert "100.03" in msg
    assert "0.05" in msg
    assert "100.00" in msg and "100.05" in msg

    ok, msg = validate_price_tick(10005, 0.10)
    assert ok is False
    assert "100.00" in msg and "100.10" in msg

    ok, msg = validate_price_tick(0, 0.05)
    assert ok is False and msg is not None

    ok, msg = validate_price_tick(-100, 0.05)
    assert ok is False and msg is not None

    ok, msg = validate_price_tick(100.05, 0.05)  # type: ignore[arg-type]
    assert ok is False and "integer" in msg.lower()

    ok, msg = validate_price_tick(True, 0.05)  # type: ignore[arg-type]
    assert ok is False and msg is not None


def test_round_to_tick_integer_paise_no_float_drift():
    # Exact hits are unchanged
    assert round_to_tick(10000, 0.05, "down") == 10000
    assert round_to_tick(10000, 0.05, "up") == 10000
    assert round_to_tick(10000, 0.05, "nearest") == 10000

    # Long stop floors ("down"), target ceils ("up")
    assert round_to_tick(10003, 0.05, "down") == 10000
    assert round_to_tick(10004, 0.05, "down") == 10000
    assert round_to_tick(10001, 0.05, "up") == 10005
    assert round_to_tick(10002, 0.05, "up") == 10005

    # Nearest (half-up)
    assert round_to_tick(10002, 0.05, "nearest") == 10000
    assert round_to_tick(10003, 0.05, "nearest") == 10005
    assert round_to_tick(10005, 0.10, "nearest") == 10010

    # 0.01 tick preserves every paisa
    assert round_to_tick(10003, 0.01, "down") == 10003
    assert round_to_tick(10003, 0.01, "up") == 10003

    # Float-trap values: 0.29, 0.14, 14.10, 19.99, 1.15
    for paise_val, tick in [(29, 0.29), (1410, 0.10), (115, 0.05), (1999, 0.05)]:
        res_down = round_to_tick(paise_val, tick, "down")
        res_up = round_to_tick(paise_val, tick, "up")
        assert type(res_down) is int
        assert type(res_up) is int
        assert res_down <= paise_val <= res_up
        assert validate_price_tick(res_down, tick) == (True, None)
        assert validate_price_tick(res_up, tick) == (True, None)

    assert round_to_tick(1999, 0.05, "down") == 1995
    assert round_to_tick(1999, 0.05, "up") == 2000

    with pytest.raises(ValueError):
        round_to_tick(10000, 0.05, "sideways")
    with pytest.raises(ValueError):
        round_to_tick(-5, 0.05, "down")
    with pytest.raises(ValueError):
        round_to_tick(10000, 0.0, "down")


def test_submit_paper_order_rejects_off_tick_prices(tmp_path):
    from backend.core import Store
    from backend.paper_execution import PaperOrderRequest, submit_paper_order

    store = Store(str(tmp_path / "d2_ord.db"))

    class _TickMarket:
        catalog = {"INFY": {"tick_size": 0.05}}

    req_bad = PaperOrderRequest(symbol="INFY", side="BUY", order_type="LIMIT", quantity=1, limit_price=100.03)
    with pytest.raises(ValueError, match="tick size"):
        submit_paper_order(store, _TickMarket(), req_bad, fixture=True)

    req_bad_stop = PaperOrderRequest(symbol="INFY", side="BUY", order_type="MARKET", quantity=1, stop_price=99.02, target_price=105.00)
    with pytest.raises(ValueError, match="stop_price"):
        submit_paper_order(store, _TickMarket(), req_bad_stop, fixture=True)


def test_engine_conservative_tick_rounding_stop_down_target_up():
    from backend.lifecycle import paise
    price = 100.03
    tick_size = 0.05
    stop_p = round_to_tick(paise(price * (1 - 0.02)), tick_size, "down")
    target_p = round_to_tick(paise(price * (1 + 0.04)), tick_size, "up")
    assert stop_p <= paise(price * (1 - 0.02))
    assert target_p >= paise(price * (1 + 0.04))
    assert validate_price_tick(stop_p, tick_size) == (True, None)
    assert validate_price_tick(target_p, tick_size) == (True, None)
