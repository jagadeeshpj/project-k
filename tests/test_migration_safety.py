from contextlib import closing
from pathlib import Path
import sqlite3

import pytest

from backend import migration_safety as ms
from backend.recovery import DatabaseLock, sha256_file


def make_db(path, rows=3):
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, sym TEXT)")
    conn.executemany("INSERT INTO orders (sym) VALUES (?)", [(f"S{i}",) for i in range(rows)])
    conn.execute("PRAGMA user_version=15")
    conn.commit()
    return conn  # left open: writes stay in the WAL


@pytest.fixture
def env(tmp_path, monkeypatch):
    local = tmp_path / "local"
    (local / "NexusPro").mkdir(parents=True)
    (local / "NexusPro" / "upstox-market.dpapi").write_bytes(b"token-A")
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    data = tmp_path / "data"
    data.mkdir()
    (data / "upstox-market.dpapi").write_bytes(b"secret-A")
    return data / "nexus.db", tmp_path / "snaps"


def snap(db, dest):
    return ms.snapshot(db, dest, allow_temp=True)


def rows(path):
    with closing(sqlite3.connect(path)) as c:
        return c.execute("SELECT COUNT(*) FROM orders").fetchone()[0]


def test_wal_uncheckpointed_writes_are_snapshotted(env):
    db, dest = env
    live = make_db(db)
    assert Path(str(db) + "-wal").stat().st_size > 0
    m = snap(db, dest)
    live.close()
    assert m["row_counts"]["orders"] == 3 and m["user_version"] == 15
    assert [(s["name"], bool(s["path"])) for s in m["secrets"]] == [("upstox-market.dpapi", False), ("upstox-market.dpapi", True)]
    assert Path(m["manifest_path"]).is_file()
    assert ms.verify(m) == {"ok": True, "problems": []}


def test_destination_guards(env):
    db, dest = env
    make_db(db).close()
    with pytest.raises(ValueError):
        ms.snapshot(db, db.parent, allow_temp=True)
    with pytest.raises(ValueError):
        ms.snapshot(db, dest)  # pytest tmp_path lives in a temp location


def test_tampered_backup_and_secret_detected(env):
    db, dest = env
    make_db(db).close()
    m = snap(db, dest)
    Path(m["snapshot_dir"], "secrets", "0-upstox-market.dpapi").write_bytes(b"x")
    assert any("secret" in p for p in ms.verify(m)["problems"])
    with open(m["backup"], "ab") as f:
        f.write(b"junk")
    result = ms.verify(m)
    assert not result["ok"] and "backup checksum mismatch" in result["problems"]


def test_rollback_restores_exact_rows_bytes_and_secrets(env):
    db, dest = env
    make_db(db).close()
    m = snap(db, dest)
    with closing(sqlite3.connect(db)) as c:
        c.execute("INSERT INTO orders (sym) VALUES ('new')")
        c.commit()
    (db.parent / "upstox-market.dpapi").write_bytes(b"secret-B")
    report = ms.rollback(m, db)
    assert report["ok"] and rows(db) == 3
    assert sha256_file(db) == m["sha256"]
    # MR-36 / protocol §1 "never overwrite DPAPI": an existing, different credential is kept current, not reverted
    assert (db.parent / "upstox-market.dpapi").read_bytes() == b"secret-B"
    kept = str(db.resolve().parent / "upstox-market.dpapi")
    assert report["kept_current"] == [kept] and kept not in report["restored_secrets"]
    assert Path(report["pre_rollback_db"]).is_file()
    assert (Path(report["pre_rollback_dir"]) / "secrets" / "0-upstox-market.dpapi").read_bytes() == b"secret-B"
    assert rows(report["pre_rollback_db"]) == 4


def test_rollback_refuses_when_owned_by_running_server(env):
    db, dest = env
    make_db(db).close()
    m = snap(db, dest)
    before = sha256_file(db)
    with DatabaseLock(db):
        with pytest.raises(RuntimeError):
            ms.rollback(m, db)
    assert sha256_file(db) == before


def test_rollback_never_touches_original_when_snapshot_tampered(env):
    db, dest = env
    make_db(db).close()
    m = snap(db, dest)
    with open(m["backup"], "ab") as f:
        f.write(b"junk")
    before = sha256_file(db)
    with pytest.raises(ValueError):
        ms.rollback(m, db)
    assert sha256_file(db) == before


def test_failed_restore_keeps_original(env, monkeypatch):
    db, dest = env
    make_db(db).close()
    m = snap(db, dest)
    before = sha256_file(db)
    real = ms.os.replace
    monkeypatch.setattr(ms.os, "replace", lambda a, b: (_ for _ in ()).throw(OSError("boom")) if str(b) == str(db.resolve()) else real(a, b))
    with pytest.raises(OSError):
        ms.rollback(m, db)
    assert sha256_file(db) == before
    assert not list(db.parent.glob(".*.restore"))


def test_localappdata_secret_restored_to_original_path(env, tmp_path):
    db, dest = env
    make_db(db).close()
    m = snap(db, dest)
    original = tmp_path / "local" / "NexusPro" / "upstox-market.dpapi"
    assert any(s["path"] == str(original.resolve()) for s in m["secrets"])
    original.write_bytes(b"token-B")
    ms.rollback(m, db)
    assert original.read_bytes() == b"token-B"  # existing credential is never overwritten (MR-36)
    original.unlink()
    report = ms.rollback(m, db)  # a missing one is restored to its original path
    assert original.read_bytes() == b"token-A" and str(original.resolve()) in report["restored_secrets"]


def test_extra_secret_paths_explicit_and_empty(env, tmp_path):
    db, dest = env
    make_db(db).close()
    assert [s["path"] for s in ms.snapshot(db, dest, allow_temp=True, extra_secret_paths=[])["secrets"]] == [None]
    extra = tmp_path / "elsewhere.dpapi"
    extra.write_bytes(b"e")
    m = ms.snapshot(db, dest, allow_temp=True, extra_secret_paths=[extra])
    assert [s["path"] for s in m["secrets"] if s["path"]] == [str(extra.resolve())]


def test_rollback_skips_secrets_for_other_machine_or_user(env, tmp_path):
    db, dest = env
    make_db(db).close()
    m = snap(db, dest)
    m["owner"] = {"machine": "other", "user": "someone"}
    original = tmp_path / "local" / "NexusPro" / "upstox-market.dpapi"
    original.write_bytes(b"token-B")
    with closing(sqlite3.connect(db)) as c:
        c.execute("INSERT INTO orders (sym) VALUES ('new')")
        c.commit()
    report = ms.rollback(m, db)
    assert report["ok"] and rows(db) == 3 and report["warnings"] and not report["restored_secrets"]
    assert original.read_bytes() == b"token-B"


def test_corrupt_target_fallback_keeps_wal_and_shm(env):
    db, dest = env
    make_db(db).close()
    m = snap(db, dest)
    db.write_bytes(b"not a database" * 100)
    wal = Path(str(db) + "-wal")
    wal.write_bytes(b"wal-bytes")
    Path(str(db) + "-shm").write_bytes(b"shm-bytes")
    report = ms.rollback(m, db)
    pre = Path(report["pre_rollback_dir"])
    assert (pre / "nexus.db-wal").read_bytes() == b"wal-bytes"
    assert (pre / "nexus.db-shm").is_file()  # shm is a rebuildable index; sqlite may rewrite it on open
    assert (pre / "nexus.db").read_bytes().startswith(b"not a database")
    assert report["ok"] and rows(db) == 3


def test_tampered_manifest_cannot_write_outside(env, tmp_path):
    db, dest = env
    make_db(db).close()
    m = snap(db, dest)
    outside = tmp_path / "outside" / "evil.dpapi"
    m["secrets"].append({"name": "evil.dpapi", "file": m["secrets"][0]["file"], "path": str(outside), "sha256": m["secrets"][0]["sha256"]})
    report = ms.rollback(m, db)
    assert not outside.exists() and report["warnings"] and report["ok"]
    m["secrets"].append({"name": "..\\x.dpapi", "file": "0-upstox-market.dpapi", "path": None, "sha256": "0"})
    assert not ms.verify(m)["ok"]
    with pytest.raises(ValueError):
        ms.rollback(m, db)
    assert not (db.parent.parent / "x.dpapi").exists()
