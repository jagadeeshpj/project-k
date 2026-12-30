"""P11 offline learning scheduler and separate free-only AI quota.

Safety invariants:
- Learning jobs NEVER run during NSE market hours (Mon-Fri 09:15-15:30 IST).
- Learning jobs NEVER run while paused, under emergency stop, while a trading
  session is active/paused/winding down, or while another learning job is running.
- Learning AI quota is strictly separate from trading-hour ``ai_usage`` and
  ``paid_ai_usage_inr`` tables (this module never reads or writes them).
- Paid AI providers are unconditionally rejected with ``PermissionError``.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from datetime import datetime
from typing import Any, Callable
from uuid import uuid4

from backend.learning.config import load_learning_settings
from backend.learning.registry import get_code_version
from backend.lifecycle import IST

MARKET_OPEN_HHMM: tuple[int, int] = (9, 15)
MARKET_CLOSE_HHMM: tuple[int, int] = (15, 30)
BLOCKING_SESSION_STATES: tuple[str, ...] = ("ACTIVE", "PAUSED", "WIND_DOWN", "ENDING")
ADVISORY_LEARNING_JOB_TYPES: frozenset[str] = frozenset({
    "advisory_learning",
    "prediction_tracking",
    "outcome_evaluation",
    "lesson_validation",
    "distributed_advisory",
})

_TRUTHY_FLAG_VALUES: frozenset[str] = frozenset({"true", "1", "yes", "on"})
_JOB_LOCK = threading.Lock()


def _resolve_ts(now_ts: float | None) -> float:
    return time.time() if now_ts is None else float(now_ts)


def _ist_date_str(now_ts: float | None = None) -> str:
    return datetime.fromtimestamp(_resolve_ts(now_ts), IST).date().isoformat()


def is_market_hours_ist(now_ts: float | None = None) -> bool:
    """Return True during NSE cash market hours: Mon-Fri 09:15 <= HH:MM < 15:30 IST."""
    dt = datetime.fromtimestamp(_resolve_ts(now_ts), IST)
    if dt.weekday() >= 5:
        return False
    hhmm = (dt.hour, dt.minute)
    return MARKET_OPEN_HHMM <= hhmm < MARKET_CLOSE_HHMM


def assert_free_provider_only(provider_id: str) -> None:
    """Reject any paid or unspecified provider for offline learning jobs."""
    normalized = (provider_id or "").strip().lower()
    if not normalized:
        raise PermissionError("Learning jobs require an explicit free-tier provider ID")
    if "paid" in normalized:
        raise PermissionError(
            f"Paid provider {provider_id!r} is forbidden for offline learning jobs"
        )


def _is_emergency_stop_active(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT value FROM settings WHERE key='emergency_stop'"
    ).fetchone()
    if not row or row[0] is None:
        return False
    return str(row[0]).strip().lower() in _TRUTHY_FLAG_VALUES


def _has_blocking_session(
    conn: sqlite3.Connection,
    active_session_states: list[str] | None,
) -> bool:
    blocking = set(BLOCKING_SESSION_STATES)
    if active_session_states is not None:
        return any(str(s).strip().upper() in blocking for s in active_session_states)
    placeholders = ",".join("?" for _ in BLOCKING_SESSION_STATES)
    row = conn.execute(
        f"SELECT 1 FROM trading_sessions WHERE state IN ({placeholders}) LIMIT 1",
        BLOCKING_SESSION_STATES,
    ).fetchone()
    return row is not None


def _is_provider_rate_limited(
    rate_buckets: Any,
    provider: str | None,
    now_ts: float | None,
) -> bool:
    if rate_buckets is None:
        return False
    ts = int(_resolve_ts(now_ts))
    # Support RateLimitBucketStore.all_snapshots(now=...)
    all_snapshots = getattr(rate_buckets, "all_snapshots", None)
    if callable(all_snapshots):
        try:
            snapshots = all_snapshots(now=ts)
        except TypeError:
            snapshots = all_snapshots()
        target = provider.strip().lower() if provider else None
        for snap in snapshots:
            snap_provider = str(snap.get("provider", "")).strip().lower()
            if target is not None and snap_provider != target:
                continue
            cooldown_until = snap.get("cooldown_until")
            if cooldown_until is not None and int(cooldown_until) > ts:
                return True
            rpd_remaining = snap.get("rpd_remaining")
            rpd_reset_at = snap.get("rpd_reset_at")
            if rpd_remaining is not None and int(rpd_remaining) <= 0:
                if rpd_reset_at is None or int(rpd_reset_at) > ts:
                    return True
            rpm_remaining = snap.get("rpm_remaining")
            rpm_reset_at = snap.get("rpm_reset_at")
            if rpm_remaining is not None and int(rpm_remaining) <= 0:
                if rpm_reset_at is None or int(rpm_reset_at) > ts:
                    return True
        return False
    # Support simple duck-typed is_rate_limited(provider) helper.
    is_limited = getattr(rate_buckets, "is_rate_limited", None)
    if callable(is_limited):
        return bool(is_limited(provider))
    return False


def can_run_learning_job(
    store,
    *,
    now_ts: float | None = None,
    active_session_states: list[str] | None = None,
    rate_buckets: Any = None,
    provider: str | None = None,
) -> tuple[bool, str]:
    """Check all scheduler gates in order; fails closed with an explicit reason."""
    with store.connect() as conn:
        settings = load_learning_settings(conn)
        if settings.paused:
            return False, "LEARNING_PAUSED"
        if _is_emergency_stop_active(conn):
            return False, "EMERGENCY_STOP_ACTIVE"
        if is_market_hours_ist(now_ts):
            return False, "MARKET_HOURS_BLOCKED"
        if _has_blocking_session(conn, active_session_states):
            return False, "SESSION_ACTIVE"
        running = conn.execute(
            "SELECT 1 FROM learning_runs WHERE state='RUNNING' LIMIT 1"
        ).fetchone()
        if running is not None:
            return False, "JOB_ALREADY_RUNNING"
    if rate_buckets is not None and _is_provider_rate_limited(rate_buckets, provider, now_ts):
        return False, "PROVIDER_RATE_LIMITED"
    return True, "READY"


def can_run_advisory_learning_job(
    store,
    *,
    now_ts: float | None = None,
    rate_buckets: Any = None,
    provider: str | None = None,
    engine_busy: bool = False,
) -> tuple[bool, str]:
    """Gate for continuous non-authorizing advisory learning (allowed during market hours).

    Safety invariants:
    - Still blocks on LEARNING_PAUSED, EMERGENCY_STOP_ACTIVE, and PROVIDER_RATE_LIMITED.
    - Yields immediately when ``engine_busy`` is True so trading latency is unaffected.
    - Advisory jobs can NEVER authorize trades, change risk limits, or use paid providers.
    """
    if engine_busy:
        return False, "TRADING_PATH_BUSY"
    if provider:
        assert_free_provider_only(provider)
    with store.connect() as conn:
        settings = load_learning_settings(conn)
        if settings.paused:
            return False, "LEARNING_PAUSED"
        if _is_emergency_stop_active(conn):
            return False, "EMERGENCY_STOP_ACTIVE"
        running = conn.execute(
            "SELECT 1 FROM learning_runs WHERE state='RUNNING' LIMIT 1"
        ).fetchone()
        if running is not None:
            return False, "JOB_ALREADY_RUNNING"
    if rate_buckets is not None and _is_provider_rate_limited(rate_buckets, provider, now_ts):
        return False, "PROVIDER_RATE_LIMITED"
    return True, "READY"


def learning_quota_used_today(
    conn: sqlite3.Connection,
    *,
    now_ts: float | None = None,
) -> int:
    """Sum ``outcome_json.ai_calls_used`` over today's IST ``learning_runs`` only."""
    today = _ist_date_str(now_ts)
    rows = conn.execute(
        "SELECT started_at, outcome_json FROM learning_runs WHERE outcome_json IS NOT NULL"
    ).fetchall()
    used = 0
    for row in rows:
        started_at = row[0]
        outcome_raw = row[1]
        if started_at is None or not outcome_raw:
            continue
        if _ist_date_str(float(started_at)) != today:
            continue
        try:
            outcome = json.loads(outcome_raw)
        except (TypeError, ValueError):
            continue
        if not isinstance(outcome, dict):
            continue
        calls = outcome.get("ai_calls_used", 0)
        if isinstance(calls, bool):
            continue
        try:
            used += max(0, int(calls))
        except (TypeError, ValueError):
            continue
    return used


def learning_quota_remaining(
    conn: sqlite3.Connection,
    *,
    now_ts: float | None = None,
) -> int:
    """Return remaining free-only AI calls for learning jobs today (IST)."""
    settings = load_learning_settings(conn)
    used = learning_quota_used_today(conn, now_ts=now_ts)
    return max(0, int(settings.learning_ai_daily_calls) - used)


def recover_orphaned_runs(store, *, now_ts: int | None = None) -> int:
    """Transition stale RUNNING rows in ``learning_runs`` to ABORTED after restart."""
    ts = int(_resolve_ts(now_ts))
    recovered = 0
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            "SELECT id, job_type, started_at FROM learning_runs WHERE state='RUNNING'"
        ).fetchall()
        for row in rows:
            run_id, job_type, started_at = row[0], row[1], row[2]
            conn.execute(
                """UPDATE learning_runs
                   SET state='ABORTED', finished_at=?, error='recovered_after_restart'
                   WHERE id=? AND state='RUNNING'""",
                (ts, run_id),
            )
            store.audit(
                "learning_run_aborted_on_recovery",
                {
                    "run_id": run_id,
                    "job_type": job_type,
                    "started_at": started_at,
                    "finished_at": ts,
                    "error": "recovered_after_restart",
                },
                conn,
                actor="system",
            )
            recovered += 1
    return recovered


def _row_to_run_dict(row: sqlite3.Row | tuple[Any, ...]) -> dict[str, Any]:
    if isinstance(row, sqlite3.Row):
        data = dict(row)
    else:
        cols = (
            "id",
            "job_type",
            "state",
            "started_at",
            "finished_at",
            "inputs_json",
            "versions_json",
            "outcome_json",
            "error",
        )
        data = dict(zip(cols, row))
    data["inputs"] = json.loads(data["inputs_json"]) if data.get("inputs_json") else {}
    data["versions"] = json.loads(data["versions_json"]) if data.get("versions_json") else {}
    data["outcome"] = json.loads(data["outcome_json"]) if data.get("outcome_json") else None
    return data


def list_runs(conn: sqlite3.Connection, *, limit: int = 50) -> list[dict[str, Any]]:
    """Return recent ``learning_runs`` ordered newest first."""
    safe_limit = max(1, int(limit))
    rows = conn.execute(
        """SELECT id, job_type, state, started_at, finished_at,
                  inputs_json, versions_json, outcome_json, error
           FROM learning_runs
           ORDER BY started_at DESC, rowid DESC
           LIMIT ?""",
        (safe_limit,),
    ).fetchall()
    return [_row_to_run_dict(r) for r in rows]


def run_learning_job(
    store,
    job_type: str,
    fn: Callable[[dict[str, Any]], dict[str, Any]],
    *,
    inputs: dict[str, Any] | None = None,
    versions: dict[str, Any] | None = None,
    ai_calls_needed: int = 0,
    provider: str | None = None,
    now_ts: float | None = None,
    active_session_states: list[str] | None = None,
    rate_buckets: Any = None,
) -> dict[str, Any]:
    """Execute an offline learning job behind all scheduler, quota, and lock gates."""
    allowed, reason = can_run_learning_job(
        store,
        now_ts=now_ts,
        active_session_states=active_session_states,
        rate_buckets=rate_buckets,
        provider=provider,
    )
    if not allowed:
        return {"ran": False, "reason": reason}

    calls_needed = max(0, int(ai_calls_needed))
    if calls_needed > 0:
        assert_free_provider_only(provider or "")
        with store.connect() as conn:
            remaining = learning_quota_remaining(conn, now_ts=now_ts)
        if remaining < calls_needed:
            return {"ran": False, "reason": "LEARNING_QUOTA_EXHAUSTED"}

    if not _JOB_LOCK.acquire(blocking=False):
        return {"ran": False, "reason": "JOB_ALREADY_RUNNING"}

    run_id = uuid4().hex
    started_ts = int(_resolve_ts(now_ts))
    inputs_dict = dict(inputs) if inputs is not None else {}
    versions_dict = dict(versions) if versions is not None else {}
    versions_dict.setdefault("code_version", get_code_version())

    try:
        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute(
                "SELECT 1 FROM learning_runs WHERE state='RUNNING' LIMIT 1"
            ).fetchone():
                return {"ran": False, "reason": "JOB_ALREADY_RUNNING"}
            conn.execute(
                """INSERT INTO learning_runs (
                    id, job_type, state, started_at, finished_at,
                    inputs_json, versions_json, outcome_json, error
                ) VALUES (?, ?, 'RUNNING', ?, NULL, ?, ?, NULL, NULL)""",
                (
                    run_id,
                    job_type,
                    started_ts,
                    json.dumps(inputs_dict, sort_keys=True),
                    json.dumps(versions_dict, sort_keys=True),
                ),
            )

        ctx: dict[str, Any] = {
            "run_id": run_id,
            "job_type": job_type,
            "started_at": started_ts,
            "inputs": inputs_dict,
            "versions": versions_dict,
            "provider": provider,
            "ai_calls_needed": calls_needed,
            "now_ts": _resolve_ts(now_ts),
        }

        try:
            raw_outcome = fn(ctx)
            outcome_dict = dict(raw_outcome) if isinstance(raw_outcome, dict) else {}
            finished_ts = int(_resolve_ts(now_ts))
            with store.connect() as conn:
                conn.execute(
                    """UPDATE learning_runs
                       SET state='COMPLETED', finished_at=?, outcome_json=?, error=NULL
                       WHERE id=?""",
                    (finished_ts, json.dumps(outcome_dict, sort_keys=True), run_id),
                )
                store.audit(
                    "learning_run_finished",
                    {
                        "run_id": run_id,
                        "job_type": job_type,
                        "state": "COMPLETED",
                        "started_at": started_ts,
                        "finished_at": finished_ts,
                        "ai_calls_used": outcome_dict.get("ai_calls_used", 0),
                    },
                    conn,
                    actor="system",
                )
            return {
                "ran": True,
                "run_id": run_id,
                "state": "COMPLETED",
                "outcome": outcome_dict,
            }
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}"
            finished_ts = int(_resolve_ts(now_ts))
            with store.connect() as conn:
                conn.execute(
                    """UPDATE learning_runs
                       SET state='FAILED', finished_at=?, error=?
                       WHERE id=?""",
                    (finished_ts, err_msg, run_id),
                )
                store.audit(
                    "learning_run_finished",
                    {
                        "run_id": run_id,
                        "job_type": job_type,
                        "state": "FAILED",
                        "started_at": started_ts,
                        "finished_at": finished_ts,
                        "error": err_msg,
                    },
                    conn,
                    actor="system",
                )
            return {
                "ran": True,
                "run_id": run_id,
                "state": "FAILED",
                "error": err_msg,
            }
    finally:
        _JOB_LOCK.release()
