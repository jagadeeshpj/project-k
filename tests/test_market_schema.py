"""M1a tests: zero-side-effect canonical market_schema package & additive SQLite v18 migration."""
from __future__ import annotations

import math
import sqlite3
import subprocess
import sys
from contextlib import closing
from decimal import Decimal

import pytest

from backend import core, schema_migrate
from backend.market_schema import (
    DQ_CODE_BITS,
    DQ_FLAG_NAMES,
    DQ_R1_INVALID_PRICE,
    DQ_R2_INVALID_VOLUME,
    DQ_R3_OUT_OF_ORDER,
    DQ_R4_DUPLICATE,
    DQ_R5_STALE_FEED,
    DQ_R6_CROSSED_BOOK,
    DQ_R7_PRICE_JUMP,
    DQ_R8_BAD_TIMESTAMP,
    DQ_R9_MISSING_INSTRUMENT,
    SCHEMA_VERSION,
    Bar,
    CorporateAction,
    DepthLevel,
    Instrument,
    SchemaVersionError,
    Tick,
    dq_flag_names,
    epoch_ms_to_utc_ns,
    epoch_s_to_utc_ns,
    from_json_line,
    is_valid_paise,
    raw_tuple_to_tick,
    record_from_dict,
    record_to_dict,
    to_json_line,
    to_paise,
)


def test_zero_side_effect_import_in_subprocess(tmp_path):
    """Importing backend.market_schema must not touch disk, sqlite, network, or load pyarrow."""
    code = (
        "import sys; "
        "import backend.market_schema as ms; "
        "assert ms.SCHEMA_VERSION == 1; "
        "forbidden = {'sqlite3', 'pyarrow', 'requests', 'httpx', 'websockets', 'duckdb', 'polars'}; "
        "loaded = forbidden & set(sys.modules); "
        "assert not loaded, f'Forbidden modules imported: {loaded}'"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(tmp_path.parent) if False else None,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout} stderr={proc.stderr}"


def test_to_paise_avoids_float_traps_and_rejects_bad_values():
    # Binary float trap: 19.99 * 100 == 1998.9999999999998 in IEEE-754
    assert to_paise(19.99) == 1999
    assert to_paise(0.1 + 0.2) == 30
    assert to_paise("2980.05") == 298005
    assert to_paise(Decimal("100.005")) == 10001  # ROUND_HALF_UP
    assert to_paise(2500) == 250000
    assert to_paise(0) == 0
    assert not is_valid_paise(0)
    assert is_valid_paise(1)
    assert to_paise(-1.5) == -150
    assert to_paise(None) is None
    assert to_paise(True) is None
    assert to_paise(math.nan) is None
    assert to_paise(math.inf) is None
    assert to_paise(-math.inf) is None
    assert to_paise("not-a-price") is None


def test_utc_ns_converters_and_boundaries():
    assert epoch_ms_to_utc_ns(1700000000123) == 1_700_000_000_123_000_000
    assert epoch_s_to_utc_ns(1700000000.5) == 1_700_000_000_500_000_000
    assert epoch_ms_to_utc_ns(0) is None
    assert epoch_ms_to_utc_ns(-10) is None
    assert epoch_ms_to_utc_ns(math.nan) is None
    assert epoch_ms_to_utc_ns(True) is None
    assert epoch_s_to_utc_ns(None) is None


def test_dq_bitmask_uniqueness_and_names():
    bits = [
        DQ_R1_INVALID_PRICE, DQ_R2_INVALID_VOLUME, DQ_R3_OUT_OF_ORDER,
        DQ_R4_DUPLICATE, DQ_R5_STALE_FEED, DQ_R6_CROSSED_BOOK,
        DQ_R7_PRICE_JUMP, DQ_R8_BAD_TIMESTAMP, DQ_R9_MISSING_INSTRUMENT,
    ]
    assert len(set(bits)) == 9
    assert set(DQ_CODE_BITS.keys()) == {f"R{i}" for i in range(1, 10)}
    assert set(DQ_FLAG_NAMES.keys()) == set(bits)
    combined = DQ_R1_INVALID_PRICE | DQ_R5_STALE_FEED | DQ_R9_MISSING_INSTRUMENT
    assert dq_flag_names(combined) == ("R1_INVALID_PRICE", "R5_STALE_FEED", "R9_MISSING_INSTRUMENT")
    assert dq_flag_names(0) == ()


def test_roundtrip_tick_bar_depth_and_version_check():
    depth = (
        DepthLevel(level=1, bid_paise=298000, bid_qty=100, ask_paise=298005, ask_qty=50),
        DepthLevel(level=2, bid_paise=297995, bid_qty=200, ask_paise=298010, ask_qty=75),
    )
    tick = Tick(
        schema_version=SCHEMA_VERSION,
        source="upstox",
        venue="NSE",
        symbol="RELIANCE",
        instrument_key="NSE_EQ|INE002A01018",
        seq=42,
        exchange_ts_ns=1_700_000_000_000_000_000,
        recv_wall_ns=1_700_000_000_010_000_000,
        recv_mono_ns=123456789,
        ltp_paise=298000,
        prev_close_paise=295000,
        volume=123456,
        bid_paise=298000,
        bid_qty=100,
        ask_paise=298005,
        ask_qty=50,
        depth=depth,
        dq_flags=DQ_R5_STALE_FEED,
        raw_pre_flag=None,
    )
    line = to_json_line(tick)
    assert from_json_line(line) == tick
    # Deterministic sorted-key encoding
    assert to_json_line(from_json_line(line)) == line

    bar = Bar(
        schema_version=SCHEMA_VERSION,
        source="upstox",
        venue="NSE",
        symbol="INFY",
        instrument_key="NSE_EQ|INE009A01021",
        interval="5m",
        bar_start_ns=1_700_000_000_000_000_000,
        bar_end_ns=1_700_000_300_000_000_000,
        open_paise=185000,
        high_paise=185500,
        low_paise=184900,
        close_paise=185250,
        volume=5000,
        trades=120,
        vwap_paise=185180,
        is_closed=True,
    )
    assert from_json_line(to_json_line(bar)) == bar
    assert from_json_line(to_json_line(depth[0])) == depth[0]

    bad = record_to_dict(tick)
    bad["schema_version"] = 999
    with pytest.raises(SchemaVersionError):
        record_from_dict(bad)


def test_instrument_and_corporate_action_models():
    inst = Instrument(
        venue="NSE",
        symbol="RELIANCE",
        series="EQ",
        instrument_key="NSE_EQ|INE002A01018",
        effective_from="2025-01-01",
        isin="INE002A01018",
    )
    assert inst.instrument_id == "NSE:RELIANCE:EQ"
    ca = CorporateAction(
        venue="NSE",
        symbol="RELIANCE",
        series="EQ",
        action_type="BONUS",
        ex_date="2024-10-28",
        ratio_num=1,
        ratio_den=1,
    )
    assert ca.action_type == "BONUS"


def test_upstox_raw_tuple_converter():
    raw = (
        "NSE_EQ|INE002A01018",
        "RELIANCE",
        "NSE_EQ",
        19.99,
        19.50,
        1700000000500,
        5000,
        ((19.95, 100, 20.00, 50),),
        1_700_000_000_510_000_000,
        999999,
        "R4_DUPLICATE",
    )
    tick = raw_tuple_to_tick(raw, seq=7)
    assert tick.venue == "NSE"
    assert tick.ltp_paise == 1999
    assert tick.prev_close_paise == 1950
    assert tick.exchange_ts_ns == 1_700_000_000_500_000_000
    assert tick.bid_paise == 1995 and tick.ask_paise == 2000
    assert tick.raw_pre_flag == "R4_DUPLICATE"
    assert len(tick.depth) == 1


def test_sqlite_v18_additive_migration_preserves_existing_data(tmp_path):
    assert core.SCHEMA_VERSION >= 18
    assert 18 in schema_migrate.STEP_DESCRIPTIONS

    src = tmp_path / "v17_like.db"
    dst = tmp_path / "v18_upgraded.db"
    store = core.Store(str(src))
    with store.connect() as c:
        c.execute("INSERT INTO orders(symbol,side,quantity,price,fee,status,created_at) "
                  "VALUES ('TCS','BUY',1,4125.0,5.0,'FILLED','2026-01-01')")
        c.execute("DROP TABLE IF EXISTS market_instruments")
        c.execute("DROP TABLE IF EXISTS corporate_actions")
        c.execute("PRAGMA user_version=17")

    plan = schema_migrate.plan(src)
    assert plan["from"] == 17 and plan["to"] == core.SCHEMA_VERSION
    assert any(step["version"] == 18 for step in plan["steps"])

    res = schema_migrate.upgrade_copy(src, dst)
    assert res["ok"] is True
    assert res["from"] == 17 and res["to"] == core.SCHEMA_VERSION
    assert "market_instruments" in res["new_tables"]
    assert "corporate_actions" in res["new_tables"]
    assert res["row_counts_after"]["orders"] == 1

    with closing(sqlite3.connect(dst)) as c:
        c.execute(
            "INSERT INTO market_instruments(venue,symbol,series,effective_from,instrument_key,isin) "
            "VALUES ('NSE','RELIANCE','EQ','2025-01-01','NSE_EQ|INE002A01018','INE002A01018')"
        )
        c.execute(
            "INSERT INTO corporate_actions(venue,symbol,series,action_type,ex_date,ratio_num,ratio_den,created_at) "
            "VALUES ('NSE','RELIANCE','EQ','BONUS','2024-10-28',1,1,'2026-01-01T00:00:00+00:00')"
        )
        c.commit()
        assert c.execute("SELECT COUNT(*) FROM market_instruments").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM corporate_actions").fetchone()[0] == 1
