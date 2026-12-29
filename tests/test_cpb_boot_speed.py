"""Checkpoint B item 12 tests: conditional PRAGMA quick_check and WAL checkpoint marker."""

from __future__ import annotations

import json
import logging
from time import time

from backend.core import Store
from backend.graceful_lifecycle import (
    GRACEFUL_MARKER_KEY,
    DrainController,
    handle_open_session_on_startup,
)
from backend.lifecycle import INTEGRITY_CHECK_KEY, INTEGRITY_CHECK_MAX_AGE_S, SessionSettings, authorize, recover


def _set_last_check(store: Store, value: str) -> None:
    with store.connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)",
            (INTEGRITY_CHECK_KEY, value),
        )


def _get_last_check(store: Store) -> str | None:
    with store.connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (INTEGRITY_CHECK_KEY,)).fetchone()
    return row[0] if row else None


def test_finish_drain_records_wal_checkpoint_clean(tmp_path):
    store = Store(tmp_path / "drain_wal.sqlite")
    now = int(time())
    dc = DrainController(deadline_s=30)
    dc.begin_drain(store, now=now)
    res = dc.finish_drain(store, expected_return_s=120, now=now + 2)

    assert res["marker"]["wal_checkpoint_clean"] is True
    with store.connect() as conn:
        raw = conn.execute("SELECT value FROM settings WHERE key=?", (GRACEFUL_MARKER_KEY,)).fetchone()
    assert raw is not None
    stored_marker = json.loads(raw[0])
    assert stored_marker["graceful"] is True
    assert stored_marker["wal_checkpoint_clean"] is True


def test_handle_open_session_returns_marker_dict(tmp_path):
    store = Store(tmp_path / "marker_ret.sqlite")
    now = int(time())
    authorize(store, SessionSettings(mode="paper", duration="60"), now + 3600, now=now)

    dc = DrainController(deadline_s=30)
    dc.begin_drain(store, now=now)
    dc.finish_drain(store, expected_return_s=120, now=now + 5)

    res = handle_open_session_on_startup(store, max_marker_age_s=600, now=now + 30)
    assert res["action"] == "RESUMED_PAUSED"
    assert res["valid_marker"] is True
    assert isinstance(res["marker"], dict)
    assert res["marker"]["graceful"] is True
    assert res["marker"]["wal_checkpoint_clean"] is True


def test_recover_skips_quick_check_when_all_conditions_hold(tmp_path, caplog):
    store = Store(tmp_path / "skip.sqlite")
    now = int(time())
    _set_last_check(store, str(now - 3600))
    marker = {"graceful": True, "wal_checkpoint_clean": True, "drained_at": now - 10}

    with caplog.at_level(logging.INFO, logger="nexus.lifecycle"):
        recover(store, now=now, graceful_marker=marker)

    assert any("PRAGMA quick_check SKIPPED" in rec.message for rec in caplog.records)
    # Timestamp must remain untouched when skipped
    assert _get_last_check(store) == str(now - 3600)


def test_recover_runs_quick_check_when_marker_missing(tmp_path, caplog):
    store = Store(tmp_path / "no_marker.sqlite")
    now = int(time())
    _set_last_check(store, str(now - 60))

    with caplog.at_level(logging.INFO, logger="nexus.lifecycle"):
        recover(store, now=now, graceful_marker=None)

    assert any("PRAGMA quick_check RUN ok" in rec.message for rec in caplog.records)
    assert _get_last_check(store) == str(now)


def test_recover_runs_quick_check_when_wal_checkpoint_not_clean(tmp_path, caplog):
    store = Store(tmp_path / "dirty_wal.sqlite")
    now = int(time())
    _set_last_check(store, str(now - 60))
    marker = {"graceful": True, "wal_checkpoint_clean": False, "drained_at": now - 10}

    with caplog.at_level(logging.INFO, logger="nexus.lifecycle"):
        recover(store, now=now, graceful_marker=marker)

    assert any("PRAGMA quick_check RUN ok" in rec.message for rec in caplog.records)
    assert _get_last_check(store) == str(now)


def test_recover_runs_quick_check_when_last_check_stale(tmp_path, caplog):
    store = Store(tmp_path / "stale.sqlite")
    now = int(time())
    _set_last_check(store, str(now - INTEGRITY_CHECK_MAX_AGE_S - 1))
    marker = {"graceful": True, "wal_checkpoint_clean": True, "drained_at": now - 10}

    with caplog.at_level(logging.INFO, logger="nexus.lifecycle"):
        recover(store, now=now, graceful_marker=marker)

    assert any("PRAGMA quick_check RUN ok" in rec.message for rec in caplog.records)
    assert _get_last_check(store) == str(now)


def test_recorder_start_runs_recover_and_verify_async(tmp_path, monkeypatch):
    from time import monotonic, sleep
    from backend.recorder import MarketRecorder

    rec = MarketRecorder(root_dir=tmp_path / "mkt")
    called = []

    def slow_verify():
        sleep(2.0)
        called.append(True)
        return {"removed_tmp": 0, "errors": []}

    monkeypatch.setattr(rec, "recover_and_verify", slow_verify)
    t0 = monotonic()
    rec.start()
    elapsed = monotonic() - t0
    rec.stop()
    assert elapsed < 0.5, f"MarketRecorder.start() blocked for {elapsed:.2f}s"
