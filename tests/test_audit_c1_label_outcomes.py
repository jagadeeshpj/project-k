"""Tests for Task C1 offline look-ahead-safe shadow outcome labeler."""
from contextlib import closing
from datetime import datetime
from pathlib import Path
import sqlite3

from backend.core import Store
from backend.learning.provenance import normalize_data_source
from backend.lifecycle import IST
from scripts.label_outcomes import run_labeling


def _ist_ts(year, month, day, hour, minute):
    return int(datetime(year, month, day, hour, minute, tzinfo=IST).timestamp())


def test_c1_candidate_outcomes_table_is_additive_and_idempotent(tmp_path: Path):
    db_path = tmp_path / "c1.db"
    store = Store(str(db_path))
    dec_ts = _ist_ts(2026, 12, 10, 10, 0)
    with store.connect() as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(candidate_outcomes)").fetchall()}
        assert {"symbol", "candidate_id", "ret_15m_pct", "ret_30m_pct", "ret_60m_pct",
                "ret_close_pct", "ret_1d_pct", "net_ret_1d_pct", "cost_pct", "mfe_pct", "mae_pct"}.issubset(cols)
        conn.execute(
            "INSERT INTO discovery_catalog VALUES (?,?,?,?,?,?,?)",
            ("NSE_EQ|INE009A01021", "INFY", "NSE", 1, 1, "2026-01-01", "2026-12-11"),
        )
        conn.execute(
            "INSERT INTO trading_sessions(id, trading_day, state, started, ends, market_close, settings, opening) "
            "VALUES ('sess-c1', '2026-12-10', 'ENDED', ?, ?, ?, '{}', '{}')",
            (dec_ts, dec_ts + 3600, dec_ts + 18000),
        )
        conn.execute(
            "INSERT INTO research_tasks(id, session_id, agent, symbol, type, priority, created, expires, attempts, "
            "state, evidence_version, payload, idempotency_key, available_at) "
            "VALUES ('cand-c1', 'sess-c1', 'Main Brain', 'INFY', 'CANDIDATE', 1, ?, ?, 0, 'COMPLETED', 'v1', '{}', 'idem-c1', ?)",
            (dec_ts, dec_ts + 3600, dec_ts),
        )
        conn.execute(
            "INSERT INTO opportunity_records(id, session_id, symbol, discovered, market_at, evidence_at, expires, "
            "reference_paise, strategy, state, evidence_links) "
            "VALUES ('cand-c1', 'sess-c1', 'INFY', ?, ?, ?, ?, 10000, 'intraday', 'REJECTED', '[]')",
            (dec_ts, dec_ts, dec_ts, dec_ts + 3600),
        )
        # Strict future intraday bars + next-day daily bar
        bars = [
            # Same-day bar BEFORE decision (must be ignored — look-ahead safety!)
            ("NSE_EQ|INE009A01021", "5m", _ist_ts(2026, 12, 10, 9, 55), "2026-12-10", 50.0, 50.0, 50.0, 50.0, 1000),
            ("NSE_EQ|INE009A01021", "5m", _ist_ts(2026, 12, 10, 10, 15), "2026-12-10", 100.0, 102.0, 99.5, 101.0, 1000),
            ("NSE_EQ|INE009A01021", "5m", _ist_ts(2026, 12, 10, 10, 30), "2026-12-10", 101.0, 103.0, 100.0, 102.0, 1000),
            ("NSE_EQ|INE009A01021", "5m", _ist_ts(2026, 12, 10, 11, 0), "2026-12-10", 102.0, 104.0, 101.0, 103.0, 1000),
            ("NSE_EQ|INE009A01021", "5m", _ist_ts(2026, 12, 10, 15, 25), "2026-12-10", 103.0, 105.0, 102.0, 104.0, 1000),
            # Next-day bar for ret_1d_pct
            ("NSE_EQ|INE009A01021", "1d", _ist_ts(2026, 12, 11, 15, 30), "2026-12-11", 104.0, 106.0, 103.0, 105.0, 5000),
        ]
        # Discover actual candle_cache_bars schema before inserting
        bar_cols = [r[1] for r in conn.execute("PRAGMA table_info(candle_cache_bars)").fetchall()]
        if "trade_date" in bar_cols:
            conn.executemany(
                "INSERT INTO candle_cache_bars(instrument_key, interval, time, trade_date, open, high, low, close, volume) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                bars,
            )
        else:
            conn.executemany(
                "INSERT INTO candle_cache_bars(instrument_key, interval, ts, open, high, low, close, volume) "
                "VALUES (?,?,?,?,?,?,?,?)",
                [(b[0], b[1], b[2], b[4], b[5], b[6], b[7], b[8]) for b in bars],
            )
        # Ensure zero mutation of decisions/orders
        conn.execute(
            "INSERT INTO decisions(symbol, score, action, reports, created_at) VALUES ('INFY', 40, 'HOLD', '[]', '2026-12-10T04:30:00Z')"
        )

    before_bytes = db_path.read_bytes()
    dry = run_labeling(db_path, apply=False)
    assert dry["mode"] == "dry-run"
    assert dry["candidate_outcomes"]["labeled"] == 1
    assert db_path.read_bytes() == before_bytes

    applied = run_labeling(db_path, apply=True)
    assert applied["mode"] == "apply"
    assert applied["candidate_outcomes"]["labeled"] == 1

    with closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM candidate_outcomes WHERE candidate_id='cand-c1'").fetchone()
        assert row is not None
        assert row["ret_15m_pct"] == 1.0
        assert row["ret_30m_pct"] == 2.0
        assert row["ret_60m_pct"] == 3.0
        assert row["ret_close_pct"] == 4.0
        assert row["ret_1d_pct"] == 5.0
        assert row["mae_pct"] == 0.5  # ignored the 50.0 bar strictly BEFORE decision_ts!
        assert row["mfe_pct"] == 5.0
        assert row["cost_pct"] is not None and row["cost_pct"] > 0
        assert row["net_ret_1d_pct"] == round(row["ret_1d_pct"] - row["cost_pct"], 4)
        assert row["data_source"].startswith("SHADOW_")
        assert normalize_data_source(row["data_source"]) == "SHADOW"
        assert conn.execute("SELECT COUNT(*) FROM decisions").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0

    # Idempotent re-run
    second = run_labeling(db_path, apply=True)
    assert second["candidate_outcomes"]["labeled"] == 0
    assert second["candidate_outcomes"]["already_labeled"] == 1


def test_c1_skips_opportunity_already_recorded_as_paper_close(tmp_path: Path):
    db_path = tmp_path / "c1_dedupe.db"
    store = Store(str(db_path))
    dec_ts = _ist_ts(2026, 12, 29, 11, 0)
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO trading_sessions(id, trading_day, state, started, ends, market_close, settings, opening) "
            "VALUES ('sess-d1', '2026-12-29', 'ENDED', ?, ?, ?, '{}', '{}')",
            (dec_ts, dec_ts + 3600, dec_ts + 18000),
        )
        conn.execute(
            "INSERT INTO research_tasks(id, session_id, agent, symbol, type, priority, created, expires, attempts, "
            "state, evidence_version, payload, idempotency_key, available_at) "
            "VALUES ('opp-paper-1', 'sess-d1', 'Main Brain', 'INFY', 'CANDIDATE', 1, ?, ?, 0, 'COMPLETED', 'v1', '{}', 'idem-d1', ?)",
            (dec_ts, dec_ts + 3600, dec_ts),
        )
        conn.execute(
            "INSERT INTO opportunity_records(id, session_id, symbol, discovered, market_at, evidence_at, expires, "
            "reference_paise, strategy, state, evidence_links) "
            "VALUES ('opp-paper-1', 'sess-d1', 'INFY', ?, ?, ?, ?, 10000, 'intraday', 'FILLED', '[]')",
            (dec_ts, dec_ts, dec_ts, dec_ts + 3600),
        )
        conn.execute(
            "INSERT INTO candidate_outcomes(symbol, candidate_id, opportunity_id, data_source, labeled_at) "
            "VALUES ('INFY', 'order:99', 'opp-paper-1', 'PAPER_CLOSE', ?)",
            (dec_ts + 1200,),
        )

    res = run_labeling(db_path, apply=True)
    assert res["candidate_outcomes"]["labeled"] == 0
    assert res["candidate_outcomes"]["already_labeled"] == 1
    assert res["candidate_outcomes"]["skipped_reasons"].get("already_labeled") == 1
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM candidate_outcomes").fetchone()[0] == 1
