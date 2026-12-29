"""Items 11 & 12: Graceful drain/shutdown, WAL checkpoint, restart marker, and startup state machine.

SAFETY:
- Emergency Stop persists across restarts.
- New entries stay BLOCKED in DRAINING, DRAINED, STARTING, RECONCILING, FEED_WAIT, and BLOCKED states.
- Valid fresh graceful_restart marker resumes open session in PAUSED entries state (requiring explicit owner resume);
  without a valid marker, the crash path (INTERRUPTED) is unchanged.
"""

from __future__ import annotations

import json
import logging
from time import time

log = logging.getLogger("nexus.lifecycle")

GRACEFUL_MARKER_KEY = "graceful_restart_marker"
DEFAULT_DRAIN_DEADLINE_S = 90
DEFAULT_MARKER_MAX_AGE_S = 600   # 10 minutes
DEFAULT_COOLOFF_S = 180          # 3 minutes


class DrainController:
    """Controls RUNNING -> DRAINING -> DRAINED transition and persists restart marker."""

    def __init__(self, *, deadline_s: int = DEFAULT_DRAIN_DEADLINE_S):
        self.deadline_s = max(5, int(deadline_s))
        self.state = "RUNNING"  # RUNNING | DRAINING | DRAINED
        self.started_at: int | None = None
        self.completed_at: int | None = None
        self.checkpointed_tasks: int = 0

    def entries_allowed(self) -> bool:
        return self.state == "RUNNING"

    def begin_drain(self, store, *, expected_return_s: int = 120, now: int | None = None) -> dict:
        ts = int(time() if now is None else now)
        if self.state == "RUNNING":
            self.state = "DRAINING"
            self.started_at = ts
            with store.connect() as conn:
                store.audit("drain_started", {"deadline_s": self.deadline_s, "expected_return_s": expected_return_s}, conn)
        return self.status()

    def finish_drain(
        self,
        store,
        *,
        queue=None,
        pacer=None,
        buckets=None,
        expected_return_s: int = 120,
        now: int | None = None,
    ) -> dict:
        ts = int(time() if now is None else now)
        released = queue.release_for_restart() if queue is not None else 0
        self.checkpointed_tasks = released
        wal_checkpoint_clean = False
        try:
            with store.connect() as conn:
                try:
                    conn.execute("PRAGMA optimize")
                except Exception as exc:  # noqa: BLE001
                    log.warning("PRAGMA optimize during drain failed: %s", exc)
                row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                wal_checkpoint_clean = row is not None and int(row[0]) == 0
        except Exception as exc:  # noqa: BLE001
            log.warning("PRAGMA wal_checkpoint(TRUNCATE) during drain failed: %s", exc)
            wal_checkpoint_clean = False
        marker = {
            "graceful": True,
            "drained_at": ts,
            "expected_return_at": ts + int(expected_return_s),
            "checkpointed_tasks": released,
            "wal_checkpoint_clean": wal_checkpoint_clean,
        }
        with store.connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)",
                (GRACEFUL_MARKER_KEY, json.dumps(marker, separators=(",", ":"))),
            )
            store.audit("drain_completed", marker, conn)
        try:
            with store.connect() as conn:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except Exception as exc:  # noqa: BLE001
            log.warning("post-marker PRAGMA wal_checkpoint(TRUNCATE) failed: %s", exc)
        self.state = "DRAINED"
        self.completed_at = ts
        return {**self.status(), "marker": marker}

    def status(self) -> dict:
        return {
            "state": self.state,
            "entries_allowed": self.entries_allowed(),
            "deadline_s": self.deadline_s,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "checkpointed_tasks": self.checkpointed_tasks,
        }


def read_valid_restart_marker(store, *, max_age_s: int = DEFAULT_MARKER_MAX_AGE_S, now: int | None = None) -> dict | None:
    """Return marker dict only if valid and fresher than `max_age_s`; else None."""
    ts = int(time() if now is None else now)
    with store.connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (GRACEFUL_MARKER_KEY,)).fetchone()
    if not row or not row[0]:
        return None
    try:
        marker = json.loads(row[0])
    except (ValueError, TypeError):
        return None
    if not isinstance(marker, dict) or marker.get("graceful") is not True:
        return None
    drained_at = marker.get("drained_at")
    if not isinstance(drained_at, (int, float)) or not (0 <= ts - drained_at <= max_age_s):
        return None
    return marker


def consume_restart_marker(store) -> None:
    with store.connect() as conn:
        conn.execute("DELETE FROM settings WHERE key=?", (GRACEFUL_MARKER_KEY,))


def handle_open_session_on_startup(
    store,
    *,
    max_marker_age_s: int = DEFAULT_MARKER_MAX_AGE_S,
    now: int | None = None,
) -> dict:
    """Handle open trading session on startup.

    - Valid fresh graceful_restart marker AND session still within window:
      resume session in `PAUSED` entries state (owner must resume explicitly) and record downtime gap.
    - Otherwise (crash / missing / expired marker):
      leave crash path unchanged (mark `INTERRUPTED`).
    """
    ts = int(time() if now is None else now)
    marker = read_valid_restart_marker(store, max_age_s=max_marker_age_s, now=ts)
    with store.connect() as conn:
        sess = conn.execute(
            "SELECT id, state, ends FROM trading_sessions WHERE state IN ('ACTIVE','PAUSED','ENDING') LIMIT 1"
        ).fetchone()
        if sess is None:
            conn.execute("DELETE FROM settings WHERE key=?", (GRACEFUL_MARKER_KEY,))
            return {"session_id": None, "action": "NONE", "valid_marker": marker is not None, "marker": marker}
        sid, st, ends = sess["id"], sess["state"], int(sess["ends"])
        if marker is not None and ends > ts:
            downtime_s = max(0, ts - int(marker["drained_at"]))
            conn.execute("UPDATE trading_sessions SET state='PAUSED' WHERE id=?", (sid,))
            conn.execute("DELETE FROM settings WHERE key=?", (GRACEFUL_MARKER_KEY,))
            store.audit(
                "session_resumed_paused",
                {"session_id": sid, "previous_state": st, "downtime_s": downtime_s, "marker_drained_at": marker["drained_at"]},
                conn,
            )
            log.info("Graceful restart resumed session %s in PAUSED state (downtime_s=%s)", sid, downtime_s)
            return {
                "session_id": sid,
                "action": "RESUMED_PAUSED",
                "downtime_s": downtime_s,
                "valid_marker": True,
                "marker": marker,
            }
        # Crash / stale / corrupt marker path unchanged -> INTERRUPTED
        conn.execute("UPDATE trading_sessions SET state='INTERRUPTED', ended=? WHERE id=?", (ts, sid))
        conn.execute("DELETE FROM settings WHERE key=?", (GRACEFUL_MARKER_KEY,))
        store.audit("session_interrupted_on_startup", {"session_id": sid, "valid_marker": marker is not None}, conn)
        log.warning("Startup marked session %s INTERRUPTED (valid_marker=%s)", sid, marker is not None)
        return {"session_id": sid, "action": "INTERRUPTED", "valid_marker": marker is not None, "marker": marker}


class StartupStateMachine:
    """STARTING -> RECONCILING -> FEED_WAIT -> READY (or BLOCKED on failed checks)."""

    def __init__(self, *, cooloff_s: int = DEFAULT_COOLOFF_S, health_timeout_s: int = 300):
        self.cooloff_s = max(0, int(cooloff_s))
        self.health_timeout_s = max(1, int(health_timeout_s))
        self.state = "STARTING"  # STARTING | RECONCILING | FEED_WAIT | READY | BLOCKED
        self.started_at: int | None = None
        self.feed_ok_at: int | None = None
        self.reconcile_clean: bool = False
        self.feeds_healthy: bool = False
        self.block_reason: str | None = None

    def entries_allowed(self) -> bool:
        return self.state == "READY"

    def advance(
        self,
        *,
        reconcile_ok: bool,
        feeds_ok: bool,
        emergency_stop: bool = False,
        now: int | None = None,
    ) -> str:
        ts = int(time() if now is None else now)
        if self.started_at is None:
            self.started_at = ts
        if emergency_stop:
            self.state = "BLOCKED"
            self.feed_ok_at = None
            self.block_reason = "Emergency Stop is active"
            return self.state
        if not reconcile_ok:
            self.reconcile_clean = False
            self.feed_ok_at = None
            if ts - self.started_at >= self.health_timeout_s:
                self.state = "BLOCKED"
                self.block_reason = "Reconciliation did not pass before startup timeout"
            else:
                self.state = "RECONCILING"
            return self.state
        self.reconcile_clean = True
        if not feeds_ok:
            self.feeds_healthy = False
            self.feed_ok_at = None
            if ts - self.started_at >= self.health_timeout_s:
                self.state = "BLOCKED"
                self.block_reason = "Market feeds unhealthy past startup timeout"
            else:
                self.state = "FEED_WAIT"
            return self.state
        self.feeds_healthy = True
        if self.feed_ok_at is None:
            self.feed_ok_at = ts
        if ts - self.feed_ok_at < self.cooloff_s:
            self.state = "FEED_WAIT"
            return self.state
        self.state = "READY"
        self.block_reason = None
        return self.state

    def status(self, *, now: int | None = None) -> dict:
        ts = int(time() if now is None else now)
        cooloff_left = 0
        if self.state == "FEED_WAIT" and self.feed_ok_at is not None:
            cooloff_left = max(0, self.cooloff_s - (ts - self.feed_ok_at))
        return {
            "state": self.state,
            "entries_allowed": self.entries_allowed(),
            "reconcile_clean": self.reconcile_clean,
            "feeds_healthy": self.feeds_healthy,
            "cooloff_s": self.cooloff_s,
            "cooloff_remaining_s": cooloff_left,
            "block_reason": self.block_reason,
        }
