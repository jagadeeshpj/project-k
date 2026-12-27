"""Isolated unit tests for scripts/backtest_deterministic_entry.py."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.cash_equity_costs import adverse_price, equity_charges
from backend.lifecycle import paise
from scripts import backtest_deterministic_entry as bt

IST = timezone(timedelta(hours=5, minutes=30))


def _create_temp_db(path: Path, bars: list[tuple], catalog: list[tuple] | None = None) -> Path:
    conn = sqlite3.connect(path)
    conn.execute(
        """CREATE TABLE candle_cache_bars (
            instrument_key TEXT NOT NULL, interval TEXT NOT NULL, time INTEGER NOT NULL,
            trade_date TEXT NOT NULL, open REAL NOT NULL, high REAL NOT NULL,
            low REAL NOT NULL, close REAL NOT NULL, volume INTEGER NOT NULL,
            PRIMARY KEY(instrument_key, interval, time)
        )"""
    )
    if bars:
        conn.executemany("INSERT INTO candle_cache_bars VALUES (?,?,?,?,?,?,?,?,?)", bars)
    if catalog is not None:
        conn.execute(
            "CREATE TABLE discovery_catalog (instrument_key TEXT PRIMARY KEY, symbol TEXT NOT NULL)"
        )
        conn.executemany("INSERT INTO discovery_catalog VALUES (?,?)", catalog)
    conn.commit()
    conn.close()
    return path


def _make_day_bars(
    instrument_key: str,
    trade_date_str: str,
    prices: list[tuple[float, float, float, float, int]],
) -> list[tuple]:
    y, m, d = map(int, trade_date_str.split("-"))
    start = datetime(y, m, d, 9, 15, tzinfo=IST)
    rows = []
    for idx, (o, h, l, c, v) in enumerate(prices):
        ts = int((start + timedelta(minutes=5 * idx)).timestamp())
        rows.append((instrument_key, "5m", ts, trade_date_str, o, h, l, c, v))
    return rows


def test_empty_cache_graceful_report(tmp_path: Path):
    db = _create_temp_db(tmp_path / "empty.db", [])
    result = bt.run_backtest(str(db))

    assert result["label"] == "SIMULATION"
    assert result["excluded_from_paper_performance"] is True
    assert result["status"] == "EMPTY_CACHE"
    assert result["database"]["read_only"] is True
    assert result["inventory"]["bar_count"] == 0
    assert result["inventory"]["symbol_count"] == 0
    assert result["inventory"]["date_range"] is None
    assert result["inventory"]["missing_for_live_parity"]
    assert result["summary"]["trade_count"] == 0
    assert result["splits"]["in_sample"]["trade_count"] == 0
    assert result["splits"]["out_of_sample"]["trade_count"] == 0
    assert result["random_control"]["matched_trade_count"] == 0


def test_next_bar_open_fill_no_lookahead_and_real_costs(tmp_path: Path):
    # Bars 0..6 are flat at 100.0 (not enough completed bars yet).
    # Bar 7 (8th completed bar) closes at 106.0 (+6% vs day open 100.0) with high turnover -> score >= 80.
    # Bar 8 opens at 110.0 (deliberate gap above signal close 106.0 to prove next-bar open fill).
    # Bar 9 hits target (high >= 110 * 1.04).
    prices = [
        (100.0, 100.5, 99.5, 100.0, 2000),   # 0
        (100.0, 100.5, 99.5, 100.0, 2000),   # 1
        (100.0, 100.5, 99.5, 100.0, 2000),   # 2
        (100.0, 100.5, 99.5, 100.0, 2000),   # 3
        (100.0, 100.5, 99.5, 100.0, 2000),   # 4
        (100.0, 100.5, 99.5, 100.0, 2000),   # 5
        (100.0, 100.5, 99.5, 100.0, 2000),   # 6
        (100.0, 106.5, 99.8, 106.0, 10000),  # 7 <- signal bar
        (110.0, 111.0, 109.0, 110.5, 5000),  # 8 <- next-bar open entry at 110.0
        (110.5, 116.0, 110.0, 115.0, 5000),  # 9 <- target hit
    ]
    ikey = "NSE_EQ|INE001A01036"
    rows = _make_day_bars(ikey, "2026-12-01", prices)
    db = _create_temp_db(tmp_path / "single.db", rows, catalog=[(ikey, "TESTCO")])

    result = bt.run_backtest(str(db), notional_rupees=2500.0, score_floor=80.0, slippage_bps=5)

    assert result["label"] == "SIMULATION"
    assert result["excluded_from_paper_performance"] is True
    assert result["summary"]["trade_count"] == 1

    trade = result["trades"][0]
    assert trade["symbol"] == "TESTCO"
    assert trade["signal_bar_index"] == 7
    assert trade["entry_bar_index"] == 8
    assert trade["entry_mark_paise"] == 11000  # Next-bar open (110.00), NOT signal close (106.00)
    assert trade["entry_bar_time"] > trade["signal_bar_time"]

    expected_entry_fill = adverse_price(11000, "BUY", slippage_bps=5)
    assert trade["entry_fill_paise"] == expected_entry_fill
    assert trade["exit_reason"] == "TARGET"
    assert trade["exit_bar_index"] == 9

    expected_exit_fill = adverse_price(trade["exit_mark_paise"], "SELL", slippage_bps=5)
    assert trade["exit_fill_paise"] == expected_exit_fill

    day = datetime(2026, 12, 1, tzinfo=IST).date()
    buy_fee = equity_charges(trade["quantity"] * expected_entry_fill, day=day, product="intraday", side="BUY", exchange="NSE").total
    sell_fee = equity_charges(trade["quantity"] * expected_exit_fill, day=day, product="intraday", side="SELL", exchange="NSE").total
    assert trade["charges_paise"] == buy_fee + sell_fee
    assert trade["charges_paise"] > 0
    assert trade["slippage_cost_paise"] > 0
    assert trade["net_pnl_paise"] == (
        trade["gross_pnl_paise"] - trade["slippage_cost_paise"] - trade["charges_paise"]
    )
    assert trade["entry_fill_paise"] * trade["quantity"] + buy_fee <= paise(Decimal("2500"))


def test_is_oos_split_and_random_control_reproducible(tmp_path: Path):
    ikey = "NSE_EQ|INE002A01018"
    all_rows = []
    # 5 distinct trading days; each day signals at bar 7 (+7% vs prev_session_close) and exits at EOD flat.
    prev_close = 100.0
    for day_offset in range(5):
        tdate = f"2026-12-{10 + day_offset:02d}"
        base = prev_close
        prices = [(base, base + 0.5, base - 0.5, base, 5000) for _ in range(7)]
        rally = round(base * 1.07, 2)
        prices.append((base, rally + 0.5, base, rally, 10000))  # bar 7 signal
        prices.append((rally, rally + 0.5, rally - 0.5, rally, 5000))  # bar 8 entry
        prices.append((rally, rally + 0.5, rally - 0.5, round(rally + 0.2, 2), 5000))  # bar 9 EOD
        prev_close = round(rally + 0.2, 2)
        all_rows.extend(_make_day_bars(ikey, tdate, prices))

    db = _create_temp_db(tmp_path / "multi.db", all_rows, catalog=[(ikey, "MULTICO")])

    r1 = bt.run_backtest(str(db), notional_rupees=2500.0, score_floor=80.0, slippage_bps=5)
    r2 = bt.run_backtest(str(db), notional_rupees=2500.0, score_floor=80.0, slippage_bps=5)

    assert r1["summary"]["trade_count"] == 5
    # 60% IS / 40% OOS -> int(5 * 0.6) = 3 IS, 2 OOS
    assert r1["splits"]["split_index"] == 3
    assert r1["splits"]["in_sample"]["trade_count"] == 3
    assert r1["splits"]["out_of_sample"]["trade_count"] == 2
    assert r1["splits"]["split_entry_date"] == "2026-12-13"
    assert [t["split"] for t in r1["trades"]] == [
        "IN_SAMPLE",
        "IN_SAMPLE",
        "IN_SAMPLE",
        "OUT_OF_SAMPLE",
        "OUT_OF_SAMPLE",
    ]
    assert r1["random_control"]["seed"] == 42
    assert r1["random_control"]["matched_trade_count"] == 5
    assert r1["random_control"] == r2["random_control"]


def test_readonly_uri_rejects_write_mode():
    with pytest.raises(ValueError, match="read-only"):
        bt.to_readonly_uri("file:data/nexus.db?mode=rw")


def test_cli_json_output_and_label(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    db = _create_temp_db(tmp_path / "cli.db", [])
    exit_code = bt.main(["--db", str(db), "--json"])
    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["label"] == "SIMULATION"
    assert payload["excluded_from_paper_performance"] is True
    assert payload["inventory"]["bar_count"] == 0
