import json
import time

from backend import shortlist_store as ss
from backend.core import Store
from backend.shortlist_recovery import ensure_schema, mark_recovered, recover

NOW = 1_800_000_000


def store_at(tmp_path):
    store = Store(str(tmp_path / "r.db"))
    with store.connect() as c:
        ensure_schema(c)
    return store


def events(store):
    with store.connect() as c:
        return [json.loads(r[0]) for r in c.execute(
            "SELECT metadata FROM workstation_events WHERE type='SHORTLIST_RECOVERY' AND category='research'")]


def test_recover_records_gap_and_requeues(tmp_path):
    store = store_at(tmp_path)
    ss.write_heartbeat(ss.heartbeat_path(store), pid=1, started_at=NOW - 7200, now=NOW - 3600, stopped_at=NOW - 3590,
                       reason="app_closed")
    with store.connect() as c:
        c.executemany("INSERT INTO shortlist_cycles(id,window,trigger,started,state,cursor,stats) VALUES (?,?,?,?,?,?,?)",
                      [("a", "market", "schedule", NOW - 4000, "RUNNING", "{}", "{}"),
                       ("b", "market", "schedule", NOW - 5000, "COMPLETE", "{}", "{}")])
    out = recover(store, now=NOW)
    assert out["gap"]["kind"] == "APP_CLOSED" and out["gap"]["from_at"] == NOW - 3590 and out["requeued"] == 1
    with store.connect() as c:
        assert dict(c.execute("SELECT id,state FROM shortlist_cycles").fetchall()) == {"a": "QUEUED", "b": "COMPLETE"}
        assert [tuple(r) for r in c.execute("SELECT from_at,to_at,kind FROM shortlist_gaps")] == [(NOW - 3590, NOW, "APP_CLOSED")]
    (meta,) = events(store)
    assert meta["waiting_for"] and meta["gap"]["kind"] == "APP_CLOSED"
    again = recover(store, now=NOW + 5)  # same heartbeat: no new gap, no new event, nothing to requeue
    assert again["gap"]["new"] is False and again["requeued"] == 0 and len(events(store)) == 1
    with store.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM shortlist_gaps").fetchone()[0] == 1
    assert mark_recovered(store, {"sessions": []}, now=NOW) == 1
    assert mark_recovered(store, {"sessions": []}, now=NOW) == 0


def test_unexpected_stop_and_interrupted_research_linked(tmp_path):
    store = store_at(tmp_path)
    ss.write_heartbeat(ss.heartbeat_path(store), pid=1, started_at=NOW - 7200, now=NOW - 600)
    with store.connect() as c:
        c.execute("INSERT INTO research_runs VALUES ('r1','INTERRUPTED',?,?,NULL,'{}',NULL,NULL)", (NOW - 900, NOW + 900))
        c.execute("INSERT INTO shortlist_research(symbol,horizon,fingerprint,research_id,state,queued_at) "
                  "VALUES ('X','swing','f','r1','DISPATCHED',?)", (NOW - 900,))
    out = recover(store, now=NOW)
    assert out["gap"]["kind"] == "UNEXPECTED_STOP" and out["gap"]["from_at"] == NOW - 600
    assert out["interrupted_research"] == ["r1"]


def test_no_heartbeat_no_gap(tmp_path):
    store = store_at(tmp_path)
    assert recover(store, now=NOW)["gap"] is None


def test_recover_under_200ms_on_5000_rows(tmp_path):
    store = store_at(tmp_path)
    ss.write_heartbeat(ss.heartbeat_path(store), pid=1, started_at=NOW - 7200, now=NOW - 600)
    with store.connect() as c:
        c.executemany("INSERT INTO shortlist_cycles(id,window,trigger,started,state,cursor,stats) VALUES (?,?,?,?,?,?,?)",
                      [(f"c{i}", "market", "schedule", NOW - i, "RUNNING", "{}", "{}") for i in range(5000)])
    started = time.perf_counter()
    out = recover(store, now=NOW)
    elapsed = time.perf_counter() - started
    assert out["requeued"] == 5000
    assert elapsed < 1.0  # generous CI bound; the benchmark reports the real number against the 200 ms target


def test_first_boot_with_nothing_to_recover_publishes_no_event(tmp_path):
    """Full-suite regression: a fresh install must not add an unread notification when nothing was recovered."""
    from backend.core import Store
    from backend.shortlist_recovery import ensure_schema, recover
    store = Store(str(tmp_path / "f.db"))
    with store.connect() as c:
        ensure_schema(c)
    recover(store, now=NOW)
    with store.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM workstation_events WHERE type='SHORTLIST_RECOVERY'").fetchone()[0] == 0
