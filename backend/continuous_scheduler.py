"""Item 3 & 10: Always-on priority review queue with persistence, expiry, dedupe, and live-reloadable limits."""

from __future__ import annotations

from datetime import datetime
import json
import sqlite3
import threading
from time import time

from pydantic import BaseModel, ConfigDict, Field

from backend.lifecycle import IST

SCHEMA = """
CREATE TABLE IF NOT EXISTS scheduler_review_queue (
    idempotency_key TEXT PRIMARY KEY,
    trading_day TEXT NOT NULL,
    symbol TEXT NOT NULL,
    horizon TEXT NOT NULL DEFAULT 'intraday',
    priority INTEGER NOT NULL DEFAULT 10,
    is_held_position INTEGER NOT NULL DEFAULT 0,
    evidence_hash TEXT NOT NULL DEFAULT '',
    payload TEXT NOT NULL DEFAULT '{}',
    state TEXT NOT NULL CHECK(state IN ('QUEUED','LEASED','DONE','EXPIRED')),
    lease_owner TEXT,
    lease_until INTEGER,
    enqueued_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sched_queue_pick
    ON scheduler_review_queue(state, trading_day, priority DESC, enqueued_at ASC);
"""


class SchedulerSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_concurrent_reviews: int = Field(2, ge=1, le=8)
    max_queue_size: int = Field(100, ge=5, le=500)
    lease_seconds: int = Field(120, ge=15, le=600)
    held_priority: int = Field(100, ge=50, le=1000)
    candidate_priority: int = Field(10, ge=1, le=49)
    held_reserve_pct: int = Field(20, ge=0, le=60)
    afternoon_reserve_pct: int = Field(25, ge=0, le=60)
    two_wave_enabled: bool = False
    two_wave_full_sample_pct: int = Field(20, ge=0, le=100)


def load_scheduler_settings(store) -> SchedulerSettings:
    with store.connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key='scheduler_settings'").fetchone()
    return SchedulerSettings.model_validate_json(row[0]) if row else SchedulerSettings()


def save_scheduler_settings(store, settings: SchedulerSettings, actor: str = "operator") -> SchedulerSettings:
    with store.connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO settings(key,value) VALUES('scheduler_settings',?)",
            (settings.model_dump_json(),),
        )
        store.audit("scheduler_settings_updated", settings.model_dump(), conn)
    return settings


def next_day_boundary_epoch(now_epoch: int | None = None) -> int:
    ts = int(time() if now_epoch is None else now_epoch)
    dt = datetime.fromtimestamp(ts, IST)
    next_mid = datetime(dt.year, dt.month, dt.day, 23, 59, 59, tzinfo=IST)
    return int(next_mid.timestamp()) + 1


def _day_str(now_epoch: int) -> str:
    return datetime.fromtimestamp(now_epoch, IST).date().isoformat()


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


class PriorityReviewQueue:
    """Bounded, restart-safe, priority-ordered queue: held positions first, instant refill."""

    def __init__(self, store, settings: SchedulerSettings | None = None):
        self.store = store
        self._lock = threading.Lock()
        self.settings = settings or load_scheduler_settings(store)
        with store.connect() as conn:
            ensure_schema(conn)

    def reload_settings(self) -> SchedulerSettings:
        with self._lock:
            self.settings = load_scheduler_settings(self.store)
            return self.settings

    def expire_stale(self, now: int | None = None) -> int:
        ts = int(time() if now is None else now)
        day = _day_str(ts)
        with self.store.connect() as conn:
            ensure_schema(conn)
            cur = conn.execute(
                """UPDATE scheduler_review_queue
                   SET state='EXPIRED', lease_owner=NULL, lease_until=NULL
                   WHERE state IN ('QUEUED','LEASED') AND (expires_at <= ? OR trading_day < ?)""",
                (ts, day),
            )
            # Release expired leases still valid for today back to QUEUED
            conn.execute(
                """UPDATE scheduler_review_queue
                   SET state='QUEUED', lease_owner=NULL, lease_until=NULL
                   WHERE state='LEASED' AND lease_until IS NOT NULL AND lease_until <= ?
                     AND expires_at > ? AND trading_day >= ?""",
                (ts, ts, day),
            )
            return int(cur.rowcount or 0)

    def enqueue(
        self,
        symbol: str,
        *,
        horizon: str = "intraday",
        is_held_position: bool = False,
        score: float = 0.0,
        evidence_hash: str = "",
        payload: dict | None = None,
        now: int | None = None,
        idempotency_key: str | None = None,
    ) -> tuple[bool, str]:
        ts = int(time() if now is None else now)
        day = _day_str(ts)
        sym = symbol.strip().upper()
        if not sym:
            return False, "INVALID_SYMBOL"
        idem = idempotency_key or f"{day}:{sym}:{horizon}:{evidence_hash or 'default'}"
        expires_at = next_day_boundary_epoch(ts)
        base_prio = self.settings.held_priority if is_held_position else self.settings.candidate_priority
        prio = int(base_prio + max(0, min(40, int(score))))
        with self.store.connect() as conn:
            ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT state FROM scheduler_review_queue WHERE idempotency_key=?",
                (idem,),
            ).fetchone()
            if existing is not None:
                return False, "DUPLICATE"
            depth = conn.execute(
                "SELECT COUNT(*) FROM scheduler_review_queue WHERE state IN ('QUEUED','LEASED') AND trading_day=?",
                (day,),
            ).fetchone()[0]
            if depth >= self.settings.max_queue_size and not is_held_position:
                return False, "QUEUE_FULL"
            conn.execute(
                """INSERT INTO scheduler_review_queue(
                       idempotency_key, trading_day, symbol, horizon, priority,
                       is_held_position, evidence_hash, payload, state,
                       enqueued_at, expires_at
                   ) VALUES(?,?,?,?,?,?,?,?, 'QUEUED', ?,?)""",
                (
                    idem, day, sym, horizon, prio,
                    1 if is_held_position else 0, evidence_hash,
                    json.dumps(payload or {}, separators=(",", ":")),
                    ts, expires_at,
                ),
            )
            return True, "QUEUED"

    def claim(self, owner: str, *, now: int | None = None) -> dict | None:
        """Atomically lease the highest-priority valid item (held positions always first)."""
        ts = int(time() if now is None else now)
        self.expire_stale(ts)
        day = _day_str(ts)
        lease_until = ts + int(self.settings.lease_seconds)
        with self.store.connect() as conn:
            ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """SELECT * FROM scheduler_review_queue
                   WHERE state='QUEUED' AND trading_day=? AND expires_at > ?
                   ORDER BY is_held_position DESC, priority DESC, enqueued_at ASC
                   LIMIT 1""",
                (day, ts),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                """UPDATE scheduler_review_queue
                   SET state='LEASED', lease_owner=?, lease_until=?
                   WHERE idempotency_key=? AND state='QUEUED'""",
                (owner, lease_until, row["idempotency_key"]),
            )
            out = dict(row)
            out["state"] = "LEASED"
            out["lease_owner"] = owner
            out["lease_until"] = lease_until
            out["payload"] = json.loads(out["payload"] or "{}")
            return out

    def heartbeat_lease(self, idempotency_key: str, owner: str, now: int | None = None) -> bool:
        """Extend lease_until only if the item is currently LEASED by owner and not yet past expires_at."""
        ts = int(time() if now is None else now)
        lease_until = ts + int(self.settings.lease_seconds)
        with self.store.connect() as conn:
            ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                """UPDATE scheduler_review_queue
                   SET lease_until=?
                   WHERE idempotency_key=? AND state='LEASED' AND lease_owner=? AND expires_at > ?""",
                (lease_until, idempotency_key, owner, ts),
            )
            return bool(cur.rowcount and cur.rowcount > 0)

    def recover_expired_leases(self, now: int | None = None) -> int:
        """Return expired LEASED items still within trading_day & expires_at back to QUEUED with audit."""
        ts = int(time() if now is None else now)
        day = _day_str(ts)
        with self.store.connect() as conn:
            ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                """UPDATE scheduler_review_queue
                   SET state='QUEUED', lease_owner=NULL, lease_until=NULL
                   WHERE state='LEASED' AND lease_until IS NOT NULL AND lease_until <= ?
                     AND expires_at > ? AND trading_day >= ?""",
                (ts, ts, day),
            )
            count = int(cur.rowcount or 0)
            if count > 0:
                self.store.audit(
                    "scheduler_leases_recovered",
                    {"count": count, "trading_day": day, "now": ts},
                    conn,
                )
            return count

    def graceful_shutdown(self, owner: str | None = None) -> int:
        """Release active LEASED items back to QUEUED cleanly inside BEGIN IMMEDIATE with audit."""
        with self.store.connect() as conn:
            ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            if owner:
                cur = conn.execute(
                    "UPDATE scheduler_review_queue SET state='QUEUED', lease_owner=NULL, lease_until=NULL WHERE state='LEASED' AND lease_owner=?",
                    (owner,),
                )
            else:
                cur = conn.execute(
                    "UPDATE scheduler_review_queue SET state='QUEUED', lease_owner=NULL, lease_until=NULL WHERE state='LEASED'"
                )
            count = int(cur.rowcount or 0)
            if count > 0:
                self.store.audit(
                    "scheduler_graceful_shutdown",
                    {"released": count, "owner": owner},
                    conn,
                )
            return count

    def complete(self, idempotency_key: str) -> None:
        with self.store.connect() as conn:
            ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE scheduler_review_queue SET state='DONE', lease_owner=NULL, lease_until=NULL WHERE idempotency_key=?",
                (idempotency_key,),
            )

    def release_for_restart(self, owner: str | None = None) -> int:
        """Return LEASED items to QUEUED so a graceful restart resumes cleanly without duplicates."""
        with self.store.connect() as conn:
            ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            if owner:
                cur = conn.execute(
                    "UPDATE scheduler_review_queue SET state='QUEUED', lease_owner=NULL, lease_until=NULL WHERE state='LEASED' AND lease_owner=?",
                    (owner,),
                )
            else:
                cur = conn.execute(
                    "UPDATE scheduler_review_queue SET state='QUEUED', lease_owner=NULL, lease_until=NULL WHERE state='LEASED'"
                )
            return int(cur.rowcount or 0)

    def stats(self, now: int | None = None) -> dict:
        ts = int(time() if now is None else now)
        day = _day_str(ts)
        with self.store.connect() as conn:
            ensure_schema(conn)
            rows = conn.execute(
                """SELECT state, is_held_position, COUNT(*)
                   FROM scheduler_review_queue WHERE trading_day=?
                   GROUP BY state, is_held_position""",
                (day,),
            ).fetchall()
        counts = {"queued": 0, "queued_held": 0, "leased": 0, "done": 0, "expired": 0}
        for st, held, n in rows:
            if st == "QUEUED":
                counts["queued"] += n
                if held:
                    counts["queued_held"] += n
            elif st == "LEASED":
                counts["leased"] += n
            elif st == "DONE":
                counts["done"] += n
            elif st == "EXPIRED":
                counts["expired"] += n
        return {**counts, "max_queue_size": self.settings.max_queue_size, "max_concurrent_reviews": self.settings.max_concurrent_reviews}
