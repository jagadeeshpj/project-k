"""Startup recovery R0 for proactive shortlisting (DS 11.1, 12). Synchronous, local SQLite only, no network.

Idempotent: a second call over the same heartbeat records no new gap, requeues nothing new and publishes no new event.
"""
import json
import sqlite3
import time
from datetime import datetime

from backend import activity
from backend import shortlist_brain, shortlist_data, shortlist_detail, shortlist_features, shortlist_rank
from backend import shortlist_research, shortlist_store, shortlist_triggers
from backend.lifecycle import IST

WAITING_FOR = ["positions", "gap_analysis", "previous_shortlist", "stage1_scan"]
RESUMABLE = ("RUNNING", "QUEUED", "INTERRUPTED")


def ensure_schema(conn) -> None:
    conn.executescript(shortlist_store.SCHEMA + shortlist_triggers.SCHEMA + shortlist_features.SCHEMA
                       + shortlist_features.EOD_SCHEMA + shortlist_data.JOBS_SCHEMA + shortlist_rank.SCHEMA
                       + shortlist_detail.SCHEMA + shortlist_research.SCHEMA + shortlist_brain.SCHEMA)


def call(store, fn, *args, **kwargs):
    """Run a helper on its own connection. Some shortlist helpers use `with conn:` on the connection they are given,
    which closes a Store ClosingConnection; a private connection keeps that harmless before and after that fix."""
    conn = store.connect()
    try:
        out = fn(conn, *args, **kwargs)
        try:
            conn.commit()
        except sqlite3.ProgrammingError:  # the helper already closed it
            pass
        return out
    finally:
        conn.close()


def _ist(ts) -> str:
    return datetime.fromtimestamp(ts, IST).strftime("%Y-%m-%d %H:%M IST")


def recover(store, *, now: float | None = None) -> dict:
    """R0: read the heartbeat, record a gap, put interrupted stage work back in the queue, link interrupted research."""
    now = time.time() if now is None else now
    beat = shortlist_store.read_heartbeat(shortlist_store.heartbeat_path(store))
    with store.connect() as conn:
        ensure_schema(conn)
    gap = None
    last = beat and (beat.get("beat_at") or beat.get("now"))
    if last:
        kind = "APP_CLOSED" if beat.get("stopped_at") else "UNEXPECTED_STOP"
        from_at = int(beat.get("stopped_at") or last)
        gid = call(store, shortlist_store.record_gap, from_at=from_at, to_at=int(now), kind=kind)
        gap = {"id": gid, "from_at": from_at, "to_at": int(now), "kind": kind, "new": gid is not None}
    with store.connect() as conn:
        requeued = conn.execute("UPDATE shortlist_cycles SET state='QUEUED' WHERE state='RUNNING'").rowcount
        try:
            interrupted = [r[0] for r in conn.execute(
                """SELECT DISTINCT s.research_id FROM shortlist_research s JOIN research_runs r ON r.id=s.research_id
                   WHERE s.state='DISPATCHED' AND r.state='INTERRUPTED'""")]
        except sqlite3.OperationalError:  # research tables absent: nothing to link
            interrupted = []
        if (gap and gap["new"]) or (gap is None and (requeued or interrupted)):  # a first boot with nothing to recover stays silent
            message = (f"Monitoring resumed; inactive from {_ist(gap['from_at'])} to {_ist(gap['to_at'])} ({gap['kind']})."
                       if gap else "Monitoring started; no previous heartbeat was found.")
            dedupe = f"shortlist-recovery:{gap['kind']}:{gap['from_at']}" if gap else f"shortlist-recovery:none:{int(now) // 60}"
            activity.publish(conn, "SHORTLIST_RECOVERY", "research", 1 if gap else 0, message,
                             {"waiting_for": WAITING_FOR, "gap": gap, "requeued": requeued,
                              "interrupted_research": interrupted}, dedupe=dedupe)
    return {"gap": gap, "requeued": requeued, "interrupted_research": interrupted}


def mark_recovered(store, plan: dict, *, now: int) -> int:
    """Store the catch-up plan on every gap that has not been recovered yet."""
    with store.connect() as conn:
        return conn.execute("UPDATE shortlist_gaps SET recovered_at=?, recovery=? WHERE recovered_at IS NULL",
                            (now, json.dumps(plan, default=str))).rowcount
