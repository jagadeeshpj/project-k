"""Phase 1 — Foundation Reliability tests (isolated tmp_path DBs only)."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
import json
import sqlite3

import pytest

from backend.app import _supervise_worker, app as nexus_app
from backend.continuous_scheduler import PriorityReviewQueue, SchedulerSettings
from backend.core import Store, verify_audit_chain
from backend.lifecycle import IST
from backend.market_intelligence import recover_discovery_checkpoint


def _ist_epoch(hour: int = 10, minute: int = 0) -> int:
    return int(datetime(2026, 12, 28, hour, minute, tzinfo=IST).timestamp())


def test_concurrent_sqlite_readers_and_writers(tmp_path):
    store = Store(str(tmp_path / "concurrent.db"))
    writers = 4
    per_writer = 15
    errors: list[BaseException] = []

    def writer(wid: int) -> None:
        try:
            for i in range(per_writer):
                store.set_setting(f"w{wid}_k{i}", f"v{wid}_{i}")
        except BaseException as exc:  # pragma: no cover - captured for assertion
            errors.append(exc)

    def reader() -> None:
        try:
            for _ in range(per_writer * 2):
                with store.connect() as conn:
                    conn.execute("SELECT COUNT(*) FROM settings").fetchone()
        except BaseException as exc:  # pragma: no cover - captured for assertion
            errors.append(exc)

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(writer, wid) for wid in range(writers)]
        futures += [pool.submit(reader) for _ in range(4)]
        for fut in futures:
            fut.result()

    assert not errors
    with store.connect() as conn:
        for wid in range(writers):
            for i in range(per_writer):
                row = conn.execute("SELECT value FROM settings WHERE key=?", (f"w{wid}_k{i}",)).fetchone()
                assert row is not None and row[0] == f"v{wid}_{i}"


def test_simultaneous_audit_calls_chain_clean(tmp_path):
    store = Store(str(tmp_path / "audit.db"))
    threads = 6
    per_thread = 10
    expected_total = threads * per_thread

    def emit(tid: int) -> None:
        for i in range(per_thread):
            store.audit("concurrent_probe", {"tid": tid, "i": i}, actor=f"t{tid}")

    with ThreadPoolExecutor(max_workers=threads) as pool:
        for fut in [pool.submit(emit, tid) for tid in range(threads)]:
            fut.result()

    with store.connect() as conn:
        count = conn.execute("SELECT COUNT(*) FROM audit_log WHERE event='concurrent_probe'").fetchone()[0]
        check = verify_audit_chain(conn, store.checkpoint_dir)
    assert count == expected_total
    assert check == {"ok": True, "problems": []}


def test_worker_crash_and_restart_priority_queue(tmp_path):
    db_path = str(tmp_path / "crash_q.db")
    now = _ist_epoch(10, 0)
    store1 = Store(db_path)
    q1 = PriorityReviewQueue(store1, SchedulerSettings(max_queue_size=20, lease_seconds=30))

    assert q1.enqueue("HELD1", is_held_position=True, score=10, evidence_hash="h1", now=now) == (True, "QUEUED")
    assert q1.enqueue("CAND1", score=80, evidence_hash="c1", now=now) == (True, "QUEUED")
    assert q1.enqueue("CAND2", score=70, evidence_hash="c2", now=now) == (True, "QUEUED")

    # Worker 1 claims two items and crashes before completing them.
    first = q1.claim("worker-1", now=now)
    second = q1.claim("worker-1", now=now)
    assert first is not None and first["symbol"] == "HELD1"
    assert second is not None and second["symbol"] == "CAND1"

    # Restart with fresh Store + PriorityReviewQueue after lease expires.
    store2 = Store(db_path)
    q2 = PriorityReviewQueue(store2, SchedulerSettings(max_queue_size=20, lease_seconds=30))
    recovered = q2.recover_expired_leases(now=now + 31)
    assert recovered == 2

    # Claim and complete every job exactly once; zero lost, zero duplicated.
    dispatched: list[str] = []
    for _ in range(5):
        item = q2.claim("worker-2", now=now + 32)
        if item is None:
            break
        dispatched.append(item["symbol"])
        q2.complete(item["idempotency_key"])

    assert dispatched == ["HELD1", "CAND1", "CAND2"]
    assert q2.stats(now=now + 32)["done"] == 3
    assert q2.stats(now=now + 32)["queued"] == 0
    assert q2.stats(now=now + 32)["leased"] == 0


def test_expired_lease_recovery_and_heartbeat_extension(tmp_path):
    store = Store(str(tmp_path / "lease.db"))
    now = _ist_epoch(10, 0)
    q = PriorityReviewQueue(store, SchedulerSettings(max_queue_size=10, lease_seconds=60))

    assert q.enqueue("INFY", score=50, evidence_hash="e1", now=now) == (True, "QUEUED")
    assert q.enqueue("TCS", score=40, evidence_hash="e2", now=now) == (True, "QUEUED")

    # No leases yet -> recovery returns 0 and writes no audit event.
    assert q.recover_expired_leases(now=now + 10) == 0
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM audit_log WHERE event='scheduler_leases_recovered'").fetchone()[0] == 0

    item_a = q.claim("worker-a", now=now)
    item_b = q.claim("worker-b", now=now)
    assert item_a is not None and item_b is not None

    # Wrong owner or expired expires_at cannot heartbeat.
    assert q.heartbeat_lease(item_a["idempotency_key"], "worker-wrong", now=now + 20) is False
    assert q.heartbeat_lease(item_a["idempotency_key"], "worker-a", now=item_a["expires_at"] + 1) is False

    # Valid heartbeat extends lease_until for worker-a only.
    assert q.heartbeat_lease(item_a["idempotency_key"], "worker-a", now=now + 40) is True
    with store.connect() as conn:
        lease_a = conn.execute(
            "SELECT lease_until FROM scheduler_review_queue WHERE idempotency_key=?",
            (item_a["idempotency_key"],),
        ).fetchone()[0]
    assert lease_a == now + 100

    # At now+61, only worker-b's lease is expired; worker-a remains leased.
    assert q.recover_expired_leases(now=now + 61) == 1
    with store.connect() as conn:
        rows = {
            r["symbol"]: (r["state"], r["lease_owner"], r["lease_until"])
            for r in conn.execute("SELECT symbol, state, lease_owner, lease_until FROM scheduler_review_queue")
        }
        audits = conn.execute("SELECT detail FROM audit_log WHERE event='scheduler_leases_recovered'").fetchall()
    assert rows[item_a["symbol"]][0] == "LEASED"
    assert rows[item_a["symbol"]][1] == "worker-a"
    assert rows[item_b["symbol"]] == ("QUEUED", None, None)
    assert len(audits) == 1
    assert json.loads(audits[0][0])["count"] == 1

    # Completing item_a prevents further heartbeats.
    q.complete(item_a["idempotency_key"])
    assert q.heartbeat_lease(item_a["idempotency_key"], "worker-a", now=now + 62) is False


def test_graceful_shutdown_and_worker_supervision(tmp_path):
    store = Store(str(tmp_path / "graceful.db"))
    now = _ist_epoch(11, 0)
    q = PriorityReviewQueue(store, SchedulerSettings(max_queue_size=10, lease_seconds=120))

    assert q.enqueue("RELIANCE", score=60, evidence_hash="r1", now=now) == (True, "QUEUED")
    assert q.enqueue("HDFCBANK", score=50, evidence_hash="h1", now=now) == (True, "QUEUED")
    a = q.claim("worker-a", now=now)
    b = q.claim("worker-b", now=now)
    assert a is not None and b is not None

    # Owner-scoped shutdown releases only worker-a.
    assert q.graceful_shutdown(owner="worker-a") == 1
    assert q.stats(now=now)["leased"] == 1
    assert q.stats(now=now)["queued"] == 1

    # Full shutdown releases remaining active leases cleanly.
    assert q.graceful_shutdown() == 1
    assert q.stats(now=now)["leased"] == 0
    assert q.stats(now=now)["queued"] == 2
    assert q.graceful_shutdown() == 0

    with store.connect() as conn:
        events = [json.loads(r[0]) for r in conn.execute("SELECT detail FROM audit_log WHERE event='scheduler_graceful_shutdown' ORDER BY id")]
        assert len(events) == 2
        assert events[0] == {"released": 1, "owner": "worker-a"}
        assert events[1] == {"released": 1, "owner": None}
        assert verify_audit_chain(conn, store.checkpoint_dir)["ok"] is True

    # Verify app.state.worker_health and _supervise_worker lifecycle transitions.
    assert isinstance(nexus_app.state.worker_health, dict)

    async def exercise_supervision() -> None:
        health: dict[str, dict] = {}

        async def ok_worker():
            await asyncio.sleep(0)
            return "ok"

        async def failing_worker():
            raise RuntimeError("boom")

        async def slow_worker():
            await asyncio.sleep(10)

        assert await _supervise_worker("ok", ok_worker(), health) == "ok"
        assert health["ok"]["state"] == "STOPPED"
        assert health["ok"]["stopped_at"] is not None
        assert health["ok"]["error_count"] == 0

        with pytest.raises(RuntimeError, match="boom"):
            await _supervise_worker("bad", failing_worker(), health)
        assert health["bad"]["state"] == "FAILED"
        assert health["bad"]["error_count"] == 1
        assert "RuntimeError: boom" in health["bad"]["last_error"]

        task = asyncio.create_task(_supervise_worker("cancel", slow_worker(), health))
        await asyncio.sleep(0)
        assert health["cancel"]["state"] == "RUNNING"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert health["cancel"]["state"] == "STOPPED"
        assert health["cancel"]["stopped_at"] is not None

    asyncio.run(exercise_supervision())


def test_discovery_checkpoint_recovery_and_backup_integrity(tmp_path):
    store = Store(str(tmp_path / "discovery.db"))
    day = "2026-12-28"
    store.audit("checkpoint_test_boot", {"day": day})

    with store.connect() as conn:
        conn.execute(
            "INSERT INTO discovery_checkpoints(day, ordinal, batch, completed_at, next_at, updated, eligible, policy, observed_seconds) "
            "VALUES(?, ?, ?, NULL, NULL, ?, ?, ?, 0)",
            (day, -7, "{corrupt-json", 1700000000, 100, "{}"),
        )

    # Missing day returns unrepaired.
    with store.connect() as conn:
        assert recover_discovery_checkpoint(conn, "2099-01-01") == {
            "day": "2099-01-01",
            "repaired": False,
            "actions": [],
        }

    # Corrupt batch + negative ordinal repaired atomically.
    with store.connect() as conn:
        result = recover_discovery_checkpoint(conn, day)
        assert result["day"] == day
        assert result["repaired"] is True
        assert set(result["actions"]) == {"reset_corrupt_batch", "clamped_ordinal"}

    with store.connect() as conn:
        row = conn.execute("SELECT ordinal, batch FROM discovery_checkpoints WHERE day=?", (day,)).fetchone()
        assert row["ordinal"] == 0
        assert json.loads(row["batch"]) == []
        # Idempotent second pass.
        assert recover_discovery_checkpoint(conn, day) == {"day": day, "repaired": False, "actions": []}

    # Online SQLite .backup() preserves integrity and audit chain.
    backup_path = tmp_path / "backup.db"
    with store.connect() as src, closing(sqlite3.connect(backup_path)) as dst:
        src.backup(dst)

    with closing(sqlite3.connect(backup_path)) as conn:
        conn.row_factory = sqlite3.Row
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert verify_audit_chain(conn, store.checkpoint_dir) == {"ok": True, "problems": []}
