"""S7 tamper-evident audit chain (MR-27), central redaction (MR-28), newer-schema refusal (MR-37)."""
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import UUID

import pytest

from backend import core
from backend.core import SCHEMA_VERSION, Store, verify_audit_chain
from backend.recovery import index_backups


def rows(path):
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute("SELECT * FROM audit_log ORDER BY id")]


def verify(store):
    with store.connect() as conn:
        return verify_audit_chain(conn, store.checkpoint_dir)


def raw(path, *statements):
    with closing(sqlite3.connect(path)) as conn:
        for statement in statements:
            conn.execute(statement)
        conn.commit()


def make_v16(path):
    """A v16 database exactly as the previous build left it: no chain columns, no triggers, a purge gap."""
    Store(str(path))
    raw(path, "DROP TRIGGER audit_log_no_update", "DROP TRIGGER audit_log_no_delete",
        *(f"ALTER TABLE audit_log DROP COLUMN {column}" for column in ("event_id", "actor", "prev_hash", "hash")),
        "INSERT INTO audit_log(event,detail,created_at) VALUES ('boot','{}','2026-01-01T00:00:00+00:00')",
        "INSERT INTO audit_log(event,detail,created_at) VALUES ('purged','{}','2026-01-02T00:00:00+00:00')",
        "INSERT INTO audit_log(event,detail,created_at) VALUES ('paper_order_filled','{\"id\": 1}','2026-01-03T00:00:00+00:00')",
        "DELETE FROM audit_log WHERE event='purged'", "PRAGMA user_version=16")


def test_chain_links_every_event(tmp_path):
    store = Store(str(tmp_path / "a.db"))
    store.audit("one", {"n": 1})
    with store.connect() as conn:
        store.audit("two", {"n": 2}, conn)
        store.audit("three", {"n": 3}, conn, actor="user")
    chain = rows(store.path)
    assert [r["event"] for r in chain] == ["one", "two", "three"]
    assert chain[0]["prev_hash"] == "" and all(b["prev_hash"] == a["hash"] for a, b in zip(chain, chain[1:]))
    assert all(UUID(r["event_id"]) and len(r["hash"]) == 64 for r in chain)
    assert [r["actor"] for r in chain] == ["system", "system", "user"]
    assert verify(store) == {"ok": True, "problems": []}


def test_rolled_back_event_leaves_no_fork(tmp_path):
    store = Store(str(tmp_path / "a.db"))
    store.audit("kept", {})
    with pytest.raises(RuntimeError), store.connect() as conn:
        store.audit("rolled_back", {}, conn)
        raise RuntimeError("business failure")
    store.audit("after", {})
    assert [r["event"] for r in rows(store.path)] == ["kept", "after"]
    assert verify(store)["ok"]


def test_direct_sql_update_and_delete_hit_trigger(tmp_path):
    store = Store(str(tmp_path / "a.db"))
    store.audit("event", {"n": 1})
    for statement in ("UPDATE audit_log SET detail='{}'", "DELETE FROM audit_log"):
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            raw(store.path, statement)
    assert len(rows(store.path)) == 1


def test_edit_after_dropping_trigger_is_detected(tmp_path):
    store = Store(str(tmp_path / "a.db"))
    for n in range(3):
        store.audit("event", {"n": n})
    raw(store.path, "DROP TRIGGER audit_log_no_update", "UPDATE audit_log SET detail='{\"n\": 9}' WHERE id=2")
    result = verify(store)
    assert not result["ok"] and any("2" in problem and "hash" in problem for problem in result["problems"])


def test_checkpoint_outside_db_detects_tail_truncation_and_mismatch(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "AUDIT_CHECKPOINT_EVERY", 2)
    store = Store(str(tmp_path / "db" / "a.db"))
    for n in range(4):
        store.audit("event", {"n": n})
    store.checkpoint_audit()  # what a clean shutdown does
    checkpoint_dir = Path(store.checkpoint_dir)
    assert checkpoint_dir == tmp_path / "db" / "audit-checkpoints"
    lines = [json.loads(line) for line in (checkpoint_dir / "checkpoints.jsonl").read_text().splitlines()]
    # every 2nd event pins the head committed before it; shutdown pins the final head
    assert [line["seq"] for line in lines] == [1, 3, 4] and set(lines[-1]) == {"seq", "hash", "ts"}
    assert verify(store)["ok"]
    raw(store.path, "DROP TRIGGER audit_log_no_delete", "DELETE FROM audit_log WHERE id=4")
    assert verify(store)["ok"] is False  # the chain itself still links; only the external checkpoint sees it
    (checkpoint_dir / "checkpoints.jsonl").write_text(json.dumps({"seq": 3, "hash": "0" * 64, "ts": "t"}) + "\n")
    assert any("checkpoint" in problem for problem in verify(store)["problems"])


def test_checkpoint_io_failure_never_fails_the_audited_action(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "AUDIT_CHECKPOINT_EVERY", 1)
    store = Store(str(tmp_path / "a.db"))
    Path(store.checkpoint_dir).write_text("not a folder")  # mkdir/open fail with OSError
    with store.connect() as conn:
        store.audit("first", {}, conn)
        store.audit("second", {}, conn)
    assert [r["event"] for r in rows(store.path)] == ["first", "second"]


def test_secrets_are_redacted_centrally(tmp_path):
    store = Store(str(tmp_path / "a.db"))
    store.audit("provider_saved", {"key": "sk-abcdefghijklmnop1234", "note": "Bearer abcdefgh12345678"})
    detail = rows(store.path)[0]["detail"]
    assert "sk-abcdef" not in detail and "abcdefgh12345678" not in detail
    assert json.loads(detail)["key"] == "[redacted]"
    assert verify(store)["ok"]


def test_v16_database_is_backfilled_additively_and_idempotently(tmp_path):
    path = tmp_path / "personal.db"
    make_v16(path)
    before = rows(path)
    assert [r["id"] for r in before] == [1, 3]
    store = Store(str(path))
    assert "pre-schema-17" in [b["label"] for b in index_backups(str(path))]
    after = rows(path)
    assert [{k: r[k] for k in ("id", "event", "detail", "created_at")} for r in after] == before
    assert [r["actor"] for r in after] == ["legacy", "legacy"] and after[1]["prev_hash"] == after[0]["hash"]
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 17
    store.audit("new", {})
    assert rows(path)[2]["prev_hash"] == after[1]["hash"] and verify(store)["ok"]
    Store(str(path))
    assert rows(path)[:2] == after


def test_refuses_database_newer_than_build(tmp_path):
    path = tmp_path / "a.db"
    Store(str(path))
    raw(path, f"PRAGMA user_version={SCHEMA_VERSION + 1}")
    with pytest.raises(RuntimeError, match="newer"):
        Store(str(path))
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION + 1


def test_restore_supersedes_stale_checkpoints_so_no_false_tamper(tmp_path):
    from backend.recovery import backup, restore_offline
    path = tmp_path / "chain.db"
    store = Store(str(path))
    for i in range(60):
        store.audit("probe", {"i": i})  # checkpoint written at seq 50
    taken = backup(path, label="probe")
    for i in range(60):
        store.audit("probe_after", {"i": i})  # checkpoint at 100 describes rows the restore will drop
    restore_offline(path, taken["name"])
    with closing(sqlite3.connect(path)) as conn:
        assert verify_audit_chain(conn, store.checkpoint_dir) == {"ok": True, "problems": []}
    assert list(Path(store.checkpoint_dir).glob("checkpoints.*.superseded"))


def test_interrupted_v17_backfill_is_rebuilt_on_next_open(tmp_path):
    path = tmp_path / "partial.db"
    store = Store(str(path))
    for i in range(5):
        store.audit("probe", {"i": i})
    with closing(sqlite3.connect(path)) as conn:  # simulate: columns added, backfill incomplete, triggers not yet made
        conn.execute("DROP TRIGGER audit_log_no_update")
        conn.execute("DROP TRIGGER audit_log_no_delete")
        conn.execute("UPDATE audit_log SET hash=NULL, prev_hash=NULL WHERE id > 2")
        conn.execute("PRAGMA user_version=16")
        conn.commit()
    reopened = Store(str(path))
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert conn.execute("SELECT COUNT(*) FROM audit_log WHERE hash IS NULL").fetchone()[0] == 0
        assert verify_audit_chain(conn, reopened.checkpoint_dir)["ok"]
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute("UPDATE audit_log SET event='x' WHERE id=1")


def test_hash_fields_cannot_be_shifted_between_columns():
    a = core.audit_hash(1, "e", "t", "ev|x", "actor", "d", "")
    b = core.audit_hash(1, "e", "t", "ev", "x|actor", "d", "")
    assert a != b
