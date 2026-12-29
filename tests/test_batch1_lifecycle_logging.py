"""Batch 1 tests: cross-session intraday square-off, graceful restart recovery, logging, favicon."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from time import time

from fastapi.testclient import TestClient

from backend.core import Store
from backend.graceful_lifecycle import (
    GRACEFUL_MARKER_KEY,
    DrainController,
    handle_open_session_on_startup,
)
from backend.lifecycle import (
    SessionSettings,
    authorize,
    intraday_positions_to_close,
    recover,
)
from backend.logging_setup import TARGET_LOGGERS, _HANDLER_TAG, configure_logging


def test_cross_session_intraday_square_off(tmp_path):
    """Intraday position opened in an INTERRUPTED session A is closed under session B (close_intraday)."""
    store = Store(tmp_path / "intraday.sqlite")
    now = int(time())
    sid_a = authorize(store, SessionSettings(mode="paper", duration="60", end_policy="close_intraday"), now + 3600, now=now)

    with store.connect() as conn:
        conn.execute("INSERT OR REPLACE INTO positions(symbol,quantity,average_price,cost_paise,updated_at) VALUES('INFY', 1, 1500.0, 150000, '2026-12-28T10:00:00+00:00')")
        conn.execute("INSERT OR REPLACE INTO managed_positions(symbol,stop,target) VALUES('INFY', 1400.0, 1600.0)")
        conn.execute(
            "INSERT OR REPLACE INTO paper_position_terms(symbol, terms, origin, session_id, created) VALUES(?,?,?,?,?)",
            ("INFY", json.dumps({"product": "intraday"}), "AGENT", sid_a, now),
        )
        conn.execute("INSERT OR REPLACE INTO positions(symbol,quantity,average_price,cost_paise,updated_at) VALUES('TCS', 1, 3800.0, 380000, '2026-12-28T10:00:00+00:00')")
        conn.execute("INSERT OR REPLACE INTO managed_positions(symbol,stop,target) VALUES('TCS', 3500.0, 4200.0)")
        conn.execute(
            "INSERT OR REPLACE INTO paper_position_terms(symbol, terms, origin, session_id, created) VALUES(?,?,?,?,?)",
            ("TCS", json.dumps({"product": "delivery"}), "AGENT", sid_a, now),
        )
        # Simulate crash interrupting session A
        conn.execute("UPDATE trading_sessions SET state='INTERRUPTED', ended=? WHERE id=?", (now + 60, sid_a))

    sid_b = authorize(store, SessionSettings(mode="paper", duration="60", end_policy="close_intraday"), now + 7200, now=now + 120)
    with store.connect() as conn:
        sess_b = dict(conn.execute("SELECT * FROM trading_sessions WHERE id=?", (sid_b,)).fetchone())
        to_close = intraday_positions_to_close(conn, sess_b)
        assert to_close == {"INFY"}

        # Non-close_intraday end_policy must still return empty set
        sid_c_row = {**sess_b, "settings": SessionSettings(mode="paper", duration="60", end_policy="retain_delivery").model_dump_json()}
        assert intraday_positions_to_close(conn, sid_c_row) == set()


def test_graceful_restart_marker_preserves_paused_after_recover(tmp_path):
    """Valid graceful marker -> PAUSED preserved through recover() + downtime logged."""
    store = Store(tmp_path / "graceful.sqlite")
    now = int(time())
    sid = authorize(store, SessionSettings(mode="paper", duration="60"), now + 3600, now=now)

    dc = DrainController(deadline_s=30)
    dc.begin_drain(store, now=now)
    dc.finish_drain(store, expected_return_s=120, now=now + 5)

    res = handle_open_session_on_startup(store, max_marker_age_s=600, now=now + 65)
    assert res["action"] == "RESUMED_PAUSED"
    assert res["downtime_s"] == 60
    assert res["valid_marker"] is True

    recover(store, now=now + 66)

    with store.connect() as conn:
        row = conn.execute("SELECT state FROM trading_sessions WHERE id=?", (sid,)).fetchone()
        audit = conn.execute(
            "SELECT detail FROM audit_log WHERE event='session_resumed_paused' ORDER BY id DESC LIMIT 1"
        ).fetchone()
    assert row["state"] == "PAUSED"
    assert audit is not None
    assert json.loads(audit["detail"])["downtime_s"] == 60


def test_missing_and_corrupt_marker_mark_interrupted(tmp_path):
    """Missing or corrupt restart markers mark active sessions INTERRUPTED."""
    # Missing marker
    s1 = Store(tmp_path / "missing.sqlite")
    now = int(time())
    sid1 = authorize(s1, SessionSettings(mode="paper", duration="60"), now + 3600, now=now)
    res1 = handle_open_session_on_startup(s1, now=now + 10)
    recover(s1, now=now + 11)
    assert res1["action"] == "INTERRUPTED" and res1["valid_marker"] is False
    with s1.connect() as conn:
        assert conn.execute("SELECT state FROM trading_sessions WHERE id=?", (sid1,)).fetchone()["state"] == "INTERRUPTED"

    # Corrupt JSON marker
    s2 = Store(tmp_path / "corrupt.sqlite")
    sid2 = authorize(s2, SessionSettings(mode="paper", duration="60"), now + 3600, now=now)
    with s2.connect() as conn:
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (GRACEFUL_MARKER_KEY, "{not-valid-json"))
    res2 = handle_open_session_on_startup(s2, now=now + 10)
    recover(s2, now=now + 11)
    assert res2["action"] == "INTERRUPTED" and res2["valid_marker"] is False
    with s2.connect() as conn:
        assert conn.execute("SELECT state FROM trading_sessions WHERE id=?", (sid2,)).fetchone()["state"] == "INTERRUPTED"
        assert conn.execute("SELECT value FROM settings WHERE key=?", (GRACEFUL_MARKER_KEY,)).fetchone() is None


def test_configure_logging_captures_loggers_and_is_idempotent(tmp_path):
    """configure_logging creates nexus.log, captures INFO from required loggers, skips uvicorn.access, and is idempotent."""
    try:
        log_path = configure_logging(tmp_path)
        assert log_path == (tmp_path / "nexus.log").resolve()

        # Calling a second time must not attach duplicate handlers.
        log_path2 = configure_logging(tmp_path)
        assert log_path2 == log_path
        for name in TARGET_LOGGERS:
            tagged = [h for h in logging.getLogger(name).handlers if getattr(h, _HANDLER_TAG, False)]
            assert len(tagged) == 1, f"expected 1 handler on {name}, got {len(tagged)}"

        # uvicorn.access must NOT have the rotating file handler attached.
        access_tagged = [h for h in logging.getLogger("uvicorn.access").handlers if getattr(h, _HANDLER_TAG, False)]
        assert access_tagged == []

        # Emit INFO from each required logger hierarchy (including uvicorn.error without manual propagate override).
        uvicorn_err = logging.getLogger("uvicorn.error")
        prev_propagate = uvicorn_err.propagate
        try:
            assert uvicorn_err.propagate is False
            logging.getLogger("nexus.test").info("nexus-info-marker")
            logging.getLogger("backend.test").info("backend-info-marker")
            logging.getLogger("uvicorn").info("uvicorn-info-marker")
            uvicorn_err.info("uvicorn-error-info-marker")
            uvicorn_err.info("Application startup complete.")
        finally:
            uvicorn_err.propagate = prev_propagate

        for name in TARGET_LOGGERS:
            for h in logging.getLogger(name).handlers:
                if getattr(h, _HANDLER_TAG, False):
                    h.flush()

        text = Path(log_path).read_text(encoding="utf-8")
        assert "nexus-info-marker" in text
        assert "backend-info-marker" in text
        assert "uvicorn-info-marker" in text
        assert "uvicorn-error-info-marker" in text
        startup_lines = [line for line in text.splitlines() if "Application startup complete." in line]
        assert len(startup_lines) == 1, f"expected 1 uvicorn.error line, got {len(startup_lines)}: {startup_lines}"
    finally:
        closed: set[int] = set()
        for name in TARGET_LOGGERS:
            logger = logging.getLogger(name)
            for h in list(logger.handlers):
                if getattr(h, _HANDLER_TAG, False):
                    logger.removeHandler(h)
                    if id(h) not in closed:
                        closed.add(id(h))
                        h.close()


def test_favicon_returns_204(tmp_path, monkeypatch):
    monkeypatch.setenv("NEXUS_DATABASE_PATH", str(tmp_path / "fav.sqlite"))
    monkeypatch.setenv("NEXUS_MARKET_MODE", "fixture")
    monkeypatch.setenv("NEXUS_LLM_ENABLED", "false")
    import importlib
    import backend.app as app_mod

    importlib.reload(app_mod)
    client = TestClient(app_mod.app, base_url="http://127.0.0.1")
    resp = client.get("/favicon.ico")
    assert resp.status_code == 204
