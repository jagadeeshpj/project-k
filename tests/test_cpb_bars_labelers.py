"""Tests for completed bar persistence, backfill CLI, outcome labeler, and orders.decision_id."""

from __future__ import annotations

from datetime import date, datetime, timedelta
import json
from pathlib import Path

import pytest

from backend import core, outcome_labeler
from backend.cash_equity_costs import BASIC, PaperTerms, compute_r_multiple
from backend.lifecycle import IST, day_key, paise, round_div
from backend.upstox import MarketError, MarketSettings, UpstoxMarket, store_settings
from scripts import backfill_trading_day_bars


def _ts(d: date, hour: int, minute: int) -> int:
    return int(datetime(d.year, d.month, d.day, hour, minute, tzinfo=IST).timestamp())


def _insert_bar(conn, instrument_key: str, interval: str, ts: int, o: float, h: float, l: float, c: float, v: int = 1000) -> None:
    conn.execute(
        """INSERT OR IGNORE INTO candle_cache_bars(
               instrument_key, interval, time, trade_date, open, high, low, close, volume
           ) VALUES (?,?,?,?,?,?,?,?,?)""",
        (instrument_key, interval, ts, day_key(ts), o, h, l, c, v),
    )


def _seed_decision(store: core.Store, symbol: str = "RELIANCE") -> int:
    with store.connect() as conn:
        cur = conn.execute(
            "INSERT INTO decisions(symbol, score, action, reports, created_at) VALUES (?,?,?,?,?)",
            (symbol, 75.0, "BUY", "{}", core.utcnow()),
        )
        return int(cur.lastrowid)


def _bypass_investor_gate(monkeypatch):
    monkeypatch.setattr("backend.investor_gate.require_investor_gate", lambda *a, **kw: None)


def test_orders_decision_id_additive_and_persisted(tmp_path: Path, monkeypatch):
    _bypass_investor_gate(monkeypatch)
    db = tmp_path / "test.db"
    store = core.Store(str(db))

    with store.connect() as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(orders)").fetchall()}
    assert version == core.SCHEMA_VERSION
    assert "decision_id" in cols

    dec_id = _seed_decision(store, "RELIANCE")
    res = core.execute(store, "RELIANCE", "BUY", 1, 100.0, decision_id=dec_id)
    assert res["status"] == "FILLED"

    with store.connect() as conn:
        row = conn.execute("SELECT id, symbol, side, decision_id FROM orders WHERE id=?", (res["id"],)).fetchone()
    assert row["decision_id"] == dec_id


def test_record_trade_close_outcome_on_sell_close(tmp_path: Path, monkeypatch):
    _bypass_investor_gate(monkeypatch)
    db = tmp_path / "test.db"
    store = core.Store(str(db))
    dec_id = _seed_decision(store, "TCS")

    buy = core.execute(store, "TCS", "BUY", 2, 1000.0, decision_id=dec_id)
    # Seed net_risk_paise on the BUY order sizing so SELL computes standardized R-multiple.
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO paper_order_sizing(order_id, details) VALUES (?, ?)",
            (buy["id"], json.dumps({"net_risk_paise": 5000})),
        )

    sell = core.execute(store, "TCS", "SELL", 2, 1050.0)
    assert sell["status"] == "FILLED"

    with store.connect() as conn:
        row = conn.execute(
            "SELECT * FROM candidate_outcomes WHERE candidate_id=? AND symbol=?",
            (f"order:{sell['id']}", "TCS"),
        ).fetchone()
        buy_row = conn.execute("SELECT fee_paise FROM orders WHERE id=?", (buy["id"],)).fetchone()
        sell_row = conn.execute("SELECT realized_paise, fee_paise FROM orders WHERE id=?", (sell["id"],)).fetchone()

    expected_charges = buy_row["fee_paise"] + sell_row["fee_paise"]
    expected_net_pnl = sell_row["realized_paise"] - buy_row["fee_paise"]

    assert row is not None
    assert row["order_id"] == sell["id"]
    assert row["decision_id"] == dec_id
    assert row["exit_price"] == pytest.approx(1050.0)
    assert row["total_charges_paise"] == expected_charges
    assert row["net_pnl_paise"] == expected_net_pnl
    assert row["net_risk_paise"] == 5000
    assert row["r_multiple"] == compute_r_multiple(expected_net_pnl, 5000)
    assert row["data_source"] == "PAPER_CLOSE"


def test_round_trip_buy_sell_fees_and_partial_proration(tmp_path: Path, monkeypatch):
    _bypass_investor_gate(monkeypatch)
    db = tmp_path / "round_trip.db"
    store = core.Store(str(db))

    # Reproduce today's 3 real intraday NSE trades with exact fees and R-multiples.
    cases = [
        ("SYNCOMF", "INE312C01025", 65, 32.17, 31.52, 260, 300, -4525, 4980, -0.96),
        ("ARIHANTCAP", "INE420B01036", 13, 58.94, 59.37, 95, 112, 447, 1895, 0.19),
        ("TIMEX", "INE064A01026", 1, 758.26, 757.85, 94, 111, -152, 1813, -0.14),
    ]
    terms_by_symbol = {
        sym: PaperTerms(exchange="NSE", isin=isin, product="intraday", plan=BASIC)
        for sym, isin, *_ in cases
    }
    monkeypatch.setattr(
        core,
        "paper_order_terms",
        lambda c, symbol, instrument, **kw: terms_by_symbol.get(symbol),
    )

    with store.connect() as conn:
        start_cash = paise(conn.execute("SELECT value FROM settings WHERE key='cash'").fetchone()[0])

    expected_cash = start_cash
    expected_day_realized = 0
    for sym, _isin, qty, buy_px, sell_px, exp_buy_fee, exp_sell_fee, exp_sell_realized, net_risk, exp_r in cases:
        buy = core.execute(store, sym, "BUY", qty, buy_px)
        with store.connect() as conn:
            conn.execute(
                "INSERT INTO paper_order_sizing(order_id, details) VALUES (?, ?)",
                (buy["id"], json.dumps({"net_risk_paise": net_risk})),
            )
        sell = core.execute(store, sym, "SELL", qty, sell_px)

        with store.connect() as conn:
            buy_row = conn.execute("SELECT fee_paise, realized_paise FROM orders WHERE id=?", (buy["id"],)).fetchone()
            sell_row = conn.execute("SELECT fee_paise, realized_paise, trading_day FROM orders WHERE id=?", (sell["id"],)).fetchone()
            co = conn.execute(
                "SELECT total_charges_paise, net_pnl_paise, net_risk_paise, r_multiple FROM candidate_outcomes WHERE candidate_id=?",
                (f"order:{sell['id']}",),
            ).fetchone()

        # Ledger accounting stays strictly unchanged (single-leg fees on each order row).
        assert buy_row["fee_paise"] == exp_buy_fee
        assert buy_row["realized_paise"] == -exp_buy_fee
        assert sell_row["fee_paise"] == exp_sell_fee
        assert sell_row["realized_paise"] == exp_sell_realized

        expected_cash -= qty * paise(buy_px) + exp_buy_fee
        expected_cash += qty * paise(sell_px) - exp_sell_fee
        expected_day_realized += buy_row["realized_paise"] + sell_row["realized_paise"]

        # candidate_outcomes includes BOTH BUY and SELL fees.
        assert co["total_charges_paise"] == exp_buy_fee + exp_sell_fee
        assert co["net_pnl_paise"] == exp_sell_realized - exp_buy_fee
        assert co["net_risk_paise"] == net_risk
        assert co["r_multiple"] == exp_r
        assert co["r_multiple"] == compute_r_multiple(co["net_pnl_paise"], net_risk)

    with store.connect() as conn:
        end_cash = paise(conn.execute("SELECT value FROM settings WHERE key='cash'").fetchone()[0])
        total_realized = conn.execute("SELECT SUM(realized_paise) FROM orders WHERE status='FILLED'").fetchone()[0]
    assert end_cash == expected_cash
    assert total_realized == expected_day_realized

    # Partial-sell pro-rata + multi-BUY add-on + prior flat round-trip isolation.
    # Cycle 1: full BUY->SELL close (fees must NOT leak into Cycle 2).
    c1_buy = core.execute(store, "INFY", "BUY", 5, 100.0)
    c1_sell = core.execute(store, "INFY", "SELL", 5, 110.0)
    # Cycle 2: two BUYs adding to the open lot (total 10 shares), then partial SELL 3 and final SELL 7.
    c2_buy1 = core.execute(store, "INFY", "BUY", 4, 100.0)
    c2_buy2 = core.execute(store, "INFY", "BUY", 6, 100.0)
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO paper_order_sizing(order_id, details) VALUES (?, ?)",
            (c2_buy2["id"], json.dumps({"net_risk_paise": 2000})),
        )
    c2_sell_part = core.execute(store, "INFY", "SELL", 3, 105.0)
    c2_sell_rest = core.execute(store, "INFY", "SELL", 7, 108.0)

    with store.connect() as conn:
        fees = {
            r["id"]: r["fee_paise"]
            for r in conn.execute(
                "SELECT id, fee_paise FROM orders WHERE id IN (?,?,?,?,?,?)",
                (c1_buy["id"], c1_sell["id"], c2_buy1["id"], c2_buy2["id"], c2_sell_part["id"], c2_sell_rest["id"]),
            ).fetchall()
        }
        s_realized = {
            r["id"]: r["realized_paise"]
            for r in conn.execute(
                "SELECT id, realized_paise FROM orders WHERE id IN (?,?)",
                (c2_sell_part["id"], c2_sell_rest["id"]),
            ).fetchall()
        }
        co_part = conn.execute(
            "SELECT total_charges_paise, net_pnl_paise, r_multiple FROM candidate_outcomes WHERE candidate_id=?",
            (f"order:{c2_sell_part['id']}",),
        ).fetchone()
        co_rest = conn.execute(
            "SELECT total_charges_paise, net_pnl_paise, r_multiple FROM candidate_outcomes WHERE candidate_id=?",
            (f"order:{c2_sell_rest['id']}",),
        ).fetchone()
        final_cash = paise(conn.execute("SELECT value FROM settings WHERE key='cash'").fetchone()[0])

    lot_buy_fee = fees[c2_buy1["id"]] + fees[c2_buy2["id"]]
    exp_part_entry_fee = round_div(lot_buy_fee * 3, 10)
    exp_rest_entry_fee = lot_buy_fee - exp_part_entry_fee

    assert co_part["total_charges_paise"] == fees[c2_sell_part["id"]] + exp_part_entry_fee
    assert co_part["net_pnl_paise"] == s_realized[c2_sell_part["id"]] - exp_part_entry_fee
    assert co_part["r_multiple"] == compute_r_multiple(co_part["net_pnl_paise"], 2000)

    assert co_rest["total_charges_paise"] == fees[c2_sell_rest["id"]] + exp_rest_entry_fee
    assert co_rest["net_pnl_paise"] == s_realized[c2_sell_rest["id"]] - exp_rest_entry_fee
    assert co_rest["r_multiple"] == compute_r_multiple(co_rest["net_pnl_paise"], 2000)
    # Exact paise conservation across partial closes with zero leak from Cycle 1.
    assert exp_part_entry_fee + exp_rest_entry_fee == lot_buy_fee

    # Verify cash ledger unaffected across Cycle 1 and Cycle 2.
    expected_cash_infy = (
        expected_cash
        - (5 * paise(100.0) + fees[c1_buy["id"]])
        + (5 * paise(110.0) - fees[c1_sell["id"]])
        - (4 * paise(100.0) + fees[c2_buy1["id"]])
        - (6 * paise(100.0) + fees[c2_buy2["id"]])
        + (3 * paise(105.0) - fees[c2_sell_part["id"]])
        + (7 * paise(108.0) - fees[c2_sell_rest["id"]])
    )
    assert final_cash == expected_cash_infy


def test_label_eod_outcomes_zero_lookahead_and_mfe_mae(tmp_path: Path):
    db = tmp_path / "test.db"
    store = core.Store(str(db))
    trade_day = date(2026, 12, 22)
    next_day = date(2026, 12, 23)
    eval_ts = _ts(trade_day, 10, 0)
    ref_price = 100.0
    key = "NSE_EQ|RELIANCE"

    with store.connect() as conn:
        outcome_labeler.ensure_schema(conn)
        # Candidate outcome row awaiting forward labels.
        conn.execute(
            """INSERT INTO candidate_outcomes(
                   symbol, candidate_id, state_at_decision, strategy, horizon,
                   reference_price, evaluated_at, data_source, labeled_at
               ) VALUES (?,?,?,?,?,?,?,?,?)""",
            ("RELIANCE", "cand-1", "VALIDATED", "mom", "intraday", ref_price, eval_ts, "TEST", eval_ts),
        )
        # Pre-decision and exact-decision bars MUST be ignored (zero lookahead).
        _insert_bar(conn, key, "5m", _ts(trade_day, 9, 55), 100.0, 200.0, 50.0, 150.0)
        _insert_bar(conn, key, "5m", _ts(trade_day, 10, 0), 100.0, 190.0, 60.0, 140.0)
        # Strictly future bars on same trading day.
        _insert_bar(conn, key, "5m", _ts(trade_day, 10, 15), 100.0, 103.0, 99.0, 102.0)   # +2%
        _insert_bar(conn, key, "5m", _ts(trade_day, 10, 30), 102.0, 106.0, 98.0, 104.0)   # +4%
        _insert_bar(conn, key, "5m", _ts(trade_day, 11, 0), 104.0, 105.0, 101.0, 103.0)   # +3%
        _insert_bar(conn, key, "5m", _ts(trade_day, 15, 25), 103.0, 104.0, 100.0, 101.0)  # close +1%
        # Next-day 1d bar for ret_1d_pct.
        _insert_bar(conn, key, "1d", _ts(next_day, 0, 0), 101.0, 110.0, 100.0, 108.0)     # +8%

        summary = outcome_labeler.label_eod_outcomes(conn, trading_day=trade_day.isoformat())
        row = conn.execute("SELECT * FROM candidate_outcomes WHERE candidate_id='cand-1'").fetchone()

    assert summary["checked"] == 1
    assert summary["labeled"] == 1
    assert row["ret_15m_pct"] == pytest.approx(2.0)
    assert row["ret_30m_pct"] == pytest.approx(4.0)
    assert row["ret_60m_pct"] == pytest.approx(3.0)
    assert row["ret_close_pct"] == pytest.approx(1.0)
    assert row["ret_1d_pct"] == pytest.approx(8.0)
    # Must NOT include the 200.0/50.0 pre-decision spike or 190.0/60.0 exact-timestamp bar!
    assert row["mfe_pct"] == pytest.approx(6.0)
    assert row["mae_pct"] == pytest.approx(-2.0)


def test_update_order_flow_alert_outcomes_zero_lookahead_and_first_hit(tmp_path: Path):
    db = tmp_path / "test.db"
    store = core.Store(str(db))
    trade_day = date(2026, 12, 22)
    alert_ts = _ts(trade_day, 10, 0)
    key = "NSE_EQ|INFY"

    with store.connect() as conn:
        from backend import order_flow_store

        order_flow_store.init(conn)
        conn.execute(
            """INSERT INTO order_flow_alerts(
                   id, dedup_key, symbol, exchange, alert_type, side, priority, ts, price,
                   reason, data_source, indicators_json, stop_reference, invalidation_conditions
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("a1", "k1", "INFY", "NSE", "BREAKOUT", "BUY", 1, alert_ts, 100.0, "r", "LIVE", "{}", 98.0, "inv"),
        )
        conn.execute(
            """INSERT INTO order_flow_alerts(
                   id, dedup_key, symbol, exchange, alert_type, side, priority, ts, price,
                   reason, data_source, indicators_json, stop_reference, invalidation_conditions
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("a2", "k2", "INFY", "NSE", "BREAKOUT", "BUY", 1, alert_ts, 100.0, "r", "LIVE", "{}", 98.0, "inv"),
        )
        conn.execute(
            """INSERT INTO order_flow_alert_outcomes(
                   alert_id, symbol, side, entry_price, stop_price, target_price, alert_ts, updated_at
               ) VALUES (?,?,?,?,?,?,?,?)""",
            ("a1", "INFY", "BUY", 100.0, 98.0, 104.0, alert_ts, alert_ts),
        )
        # a2 already has first_hit='STOP' which MUST NOT be overwritten.
        conn.execute(
            """INSERT INTO order_flow_alert_outcomes(
                   alert_id, symbol, side, entry_price, stop_price, target_price, alert_ts, first_hit, updated_at
               ) VALUES (?,?,?,?,?,?,?,?,?)""",
            ("a2", "INFY", "BUY", 100.0, 98.0, 104.0, alert_ts, "STOP", alert_ts),
        )
        # Bar AT alert_ts hits stop (95.0) -> MUST be ignored (zero lookahead).
        _insert_bar(conn, key, "5m", _ts(trade_day, 10, 0), 100.0, 101.0, 95.0, 99.0)
        # Strictly future bars.
        _insert_bar(conn, key, "5m", _ts(trade_day, 10, 5), 100.0, 102.0, 99.5, 101.0)    # +1%
        _insert_bar(conn, key, "5m", _ts(trade_day, 10, 15), 101.0, 104.5, 100.5, 103.0)  # hits TARGET 104, +3%
        _insert_bar(conn, key, "5m", _ts(trade_day, 10, 30), 103.0, 103.5, 97.0, 99.0)    # later hits stop, -1%

        summary = outcome_labeler.update_order_flow_alert_outcomes(conn)
        r1 = conn.execute("SELECT * FROM order_flow_alert_outcomes WHERE alert_id='a1'").fetchone()
        r2 = conn.execute("SELECT * FROM order_flow_alert_outcomes WHERE alert_id='a2'").fetchone()

    assert summary["updated"] == 2
    assert r1["ret_5m"] == pytest.approx(1.0)
    assert r1["ret_15m"] == pytest.approx(3.0)
    assert r1["ret_30m"] == pytest.approx(-1.0)
    assert r1["ret_close"] == pytest.approx(-1.0)
    assert r1["mfe_pct"] == pytest.approx(4.5)
    assert r1["mae_pct"] == pytest.approx(-3.0)
    assert r1["first_hit"] == "TARGET"
    # Existing non-null first_hit on a2 preserved.
    assert r2["first_hit"] == "STOP"


def test_upstox_persist_completed_bars_insert_or_ignore(tmp_path: Path):
    db = tmp_path / "test.db"
    store = core.Store(str(db))
    today = date(2026, 12, 29)
    yesterday = today - timedelta(days=1)
    ts_old = _ts(yesterday, 10, 0)
    ts_today = _ts(today, 10, 0)

    with store.connect() as conn:
        _insert_bar(conn, "NSE_EQ|TEST", "5m", ts_old, 100.0, 101.0, 99.0, 100.5, 500)

    rows = [
        {"time": ts_old, "open": 999.0, "high": 999.0, "low": 999.0, "close": 999.0, "volume": 999},
        {"time": ts_today, "open": 102.0, "high": 103.0, "low": 101.0, "close": 102.5, "volume": 100},
    ]
    UpstoxMarket._persist_completed_bars(store, "NSE_EQ|TEST", "5m", rows, today)
    UpstoxMarket._persist_completed_bars(store, "NSE_EQ|TEST", "1m", rows, today)

    with store.connect() as conn:
        saved = conn.execute(
            "SELECT interval, time, open, close, volume FROM candle_cache_bars WHERE instrument_key='NSE_EQ|TEST'"
        ).fetchall()
    # Only yesterday's bar exists, and its original values were NOT overwritten.
    assert len(saved) == 1
    assert saved[0]["interval"] == "5m"
    assert saved[0]["time"] == ts_old
    assert saved[0]["open"] == pytest.approx(100.0)
    assert saved[0]["volume"] == 500


class _FakeMarket:
    def __init__(self, *, token_status: str = "VALID", bars_by_iv=None, raise_error=None):
        self._token_status = token_status
        self._bars_by_iv = bars_by_iv or {}
        self._raise_error = raise_error
        self.calls = []

    def status(self, settings):
        return {"token_status": self._token_status}

    def symbol_key(self, settings, symbol):
        return f"NSE_EQ|{symbol}"

    def candles(self, settings, symbol, interval, start, end):
        self.calls.append((symbol, interval, start, end))
        if self._raise_error is not None:
            raise self._raise_error
        return list(self._bars_by_iv.get(interval, []))


def test_backfill_trading_day_bars_idempotent_and_token_expired(tmp_path: Path):
    db = tmp_path / "test.db"
    store = core.Store(str(db))
    target = date(2026, 12, 22)
    store_settings(store, MarketSettings(enabled=True))
    _seed_decision(store, "HDFCBANK")
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO orders(symbol, side, quantity, price, fee, status, created_at, trading_day) VALUES (?,?,?,?,?,?,?,?)",
            ("HDFCBANK", "BUY", 1, 1700.0, 0.5, "FILLED", f"{target.isoformat()}T05:00:00+00:00", target.isoformat()),
        )
        conn.execute(
            "INSERT INTO orders(symbol, side, quantity, price, fee, status, created_at, trading_day) VALUES (?,?,?,?,?,?,?,?)",
            ("ICICIBANK", "BUY", 1, 1300.0, 0.5, "FILLED", f"{target.isoformat()}T05:10:00+00:00", target.isoformat()),
        )

    bar_5m = {"time": _ts(target, 10, 0), "open": 100.0, "high": 102.0, "low": 99.0, "close": 101.0, "volume": 1000}
    bar_1d = {"time": _ts(target, 0, 0), "open": 100.0, "high": 105.0, "low": 98.0, "close": 104.0, "volume": 5000}
    market = _FakeMarket(token_status="VALID", bars_by_iv={"5m": [bar_5m], "1d": [bar_1d]})

    first = backfill_trading_day_bars.run_backfill(
        db_path=str(db), target_date=target, limit=10, intervals=("5m", "1d"), market=market
    )
    assert first["symbols_attempted"] == 2
    assert first["bars_inserted"] == 4
    assert first["by_interval"] == {"5m": 2, "1d": 2}
    assert first["errors"] == []

    # Second run MUST be idempotent (0 new rows inserted, existing rows untouched).
    second = backfill_trading_day_bars.run_backfill(
        db_path=str(db), target_date=target, limit=10, intervals=("5m", "1d"), market=market
    )
    assert second["symbols_attempted"] == 2
    assert second["bars_inserted"] == 0

    # Expired token exits cleanly with clear JSON summary and zero API calls.
    expired_market = _FakeMarket(token_status="EXPIRED")
    expired = backfill_trading_day_bars.run_backfill(
        db_path=str(db), target_date=target, limit=10, intervals=("5m", "1d"), market=expired_market
    )
    assert expired["token_status"] == "EXPIRED"
    assert expired["symbols_attempted"] == 0
    assert expired["bars_inserted"] == 0
    assert expired_market.calls == []
    assert expired["errors"]

    # 401 during fetch stops cleanly with AUTH_FAILED.
    auth_fail_market = _FakeMarket(token_status="VALID", raise_error=MarketError("Unauthorized", 401))
    auth_fail = backfill_trading_day_bars.run_backfill(
        db_path=str(db), target_date=target, limit=10, intervals=("5m", "1d"), market=auth_fail_market
    )
    assert auth_fail["token_status"] == "AUTH_FAILED"
    assert auth_fail["bars_inserted"] == 0
    assert len(auth_fail_market.calls) == 1
