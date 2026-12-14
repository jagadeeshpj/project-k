import hashlib
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from backend import core, schema_migrate
from backend.schema_migrate import MigrationFailed, inspect, plan, upgrade_copy

# Oldest schema: the base CREATE statements from core.Store.init, no user_version.
LEGACY_DDL = """
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE positions (symbol TEXT PRIMARY KEY, quantity INTEGER NOT NULL, average_price REAL NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE orders (id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT NOT NULL, side TEXT NOT NULL, quantity INTEGER NOT NULL, price REAL NOT NULL, fee REAL NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE order_requests (request_id TEXT PRIMARY KEY, order_id INTEGER NOT NULL REFERENCES orders(id));
CREATE TABLE ai_usage (id INTEGER PRIMARY KEY AUTOINCREMENT, provider TEXT NOT NULL, day TEXT NOT NULL, tokens INTEGER NOT NULL, cost REAL NOT NULL);
CREATE TABLE managed_positions (symbol TEXT PRIMARY KEY, stop REAL NOT NULL, target REAL NOT NULL);
CREATE TABLE decisions (id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT NOT NULL, score REAL NOT NULL, action TEXT NOT NULL, reports TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE audit_log (id INTEGER PRIMARY KEY AUTOINCREMENT, event TEXT NOT NULL, detail TEXT NOT NULL, created_at TEXT NOT NULL);
"""


def sha(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def count(path, table) -> int:
    with closing(sqlite3.connect(path)) as c:
        return c.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]


@pytest.fixture
def legacy_db(tmp_path):
    path = tmp_path / "legacy.db"
    with closing(sqlite3.connect(path)) as c:
        c.executescript(LEGACY_DDL)
        c.executemany("INSERT INTO settings VALUES (?,?)", [("cash", "7500"), ("mode", "PAPER"), ("note", "keep")])
        c.execute("INSERT INTO orders VALUES (1,'TCS','BUY',2,4125.0,12.5,'FILLED','2025-01-01T10:00:00+00:00')")
        c.execute("INSERT INTO orders VALUES (2,'INFY','BUY',1,1850.0,5.0,'FILLED','2025-01-02T10:00:00+00:00')")
        c.execute("INSERT INTO order_requests VALUES ('req-1',1)")
        c.executemany("INSERT INTO positions VALUES (?,?,?,?)",
                      [("TCS", 2, 4125.0, "2025-01-01"), ("INFY", 1, 1850.0, "2025-01-02")])
        c.execute("INSERT INTO audit_log(event,detail,created_at) VALUES ('boot','{}','2025-01-01')")
        c.execute("INSERT INTO decisions(symbol,score,action,reports,created_at) VALUES ('TCS',61.0,'BUY','[]','2025-01-01')")
        c.commit()
    return path


@pytest.fixture
def current_db(tmp_path):
    path = tmp_path / "current.db"
    store = core.Store(str(path))
    with store.connect() as c:
        c.execute("UPDATE settings SET value='4321' WHERE key='cash'")
        c.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('custom','x')")
        c.execute("INSERT INTO orders(symbol,side,quantity,price,fee,status,created_at) "
                  "VALUES ('RELIANCE','BUY',3,2980.0,9.0,'FILLED','2025-02-01')")
        c.execute("INSERT INTO positions(symbol,quantity,average_price,updated_at) VALUES ('RELIANCE',3,2980.0,'2025-02-01')")
        c.execute("INSERT INTO audit_log(event,detail,created_at) VALUES ('paper_order','{}','2025-02-01')")
    return path


def test_step_table_covers_every_version():
    assert set(range(1, core.SCHEMA_VERSION + 1)) <= set(schema_migrate.STEP_DESCRIPTIONS)


def test_inspect_legacy_is_read_only(legacy_db):
    before = sha(legacy_db)
    info = inspect(legacy_db)
    assert info["user_version"] == 0 and info["is_nexus"]
    assert info["row_counts"]["orders"] == 2 and info["row_counts"]["settings"] == 3
    assert sha(legacy_db) == before
    assert not Path(str(legacy_db) + "-wal").exists()


def test_inspect_current_version(current_db):
    info = inspect(current_db)
    assert info["user_version"] == core.SCHEMA_VERSION and info["is_nexus"]
    assert info["row_counts"]["audit_log"] == 1


def test_inspect_rejects_non_nexus(tmp_path):
    other = tmp_path / "other.db"
    with closing(sqlite3.connect(other)) as c:
        c.execute("CREATE TABLE t (a)")
        c.commit()
    garbage = tmp_path / "garbage.db"
    garbage.write_bytes(b"this is not sqlite" * 50)
    assert inspect(other)["is_nexus"] is False
    assert inspect(garbage)["is_nexus"] is False
    with pytest.raises(FileNotFoundError):
        inspect(tmp_path / "missing.db")
    assert plan(other)["steps"] == []
    with pytest.raises(MigrationFailed):
        upgrade_copy(other, tmp_path / "out.db")


def test_plan_from_legacy_lists_every_step(legacy_db):
    p = plan(legacy_db)
    assert p["from"] == 0 and p["to"] == core.SCHEMA_VERSION
    assert [s["version"] for s in p["steps"]] == list(range(1, core.SCHEMA_VERSION + 1))
    assert all(s["description"] for s in p["steps"])


def test_plan_current_is_empty(current_db):
    assert plan(current_db)["steps"] == []


def test_upgrade_legacy_preserves_rows_and_src(legacy_db, tmp_path):
    before_hash, before = sha(legacy_db), inspect(legacy_db)
    dst = tmp_path / "out" / "upgraded.db"
    report = upgrade_copy(legacy_db, dst)
    assert sha(legacy_db) == before_hash
    assert report["ok"] and report["from"] == 0 and report["to"] == core.SCHEMA_VERSION
    assert report["integrity"] == ["ok"] and report["diffs"] == []
    for table, n in before["row_counts"].items():
        assert count(dst, table) >= n
    with closing(sqlite3.connect(dst)) as c:
        assert dict(c.execute("SELECT key,value FROM settings WHERE key IN ('cash','note')")) == {"cash": "7500", "note": "keep"}
        assert c.execute("SELECT symbol,quantity,cost_paise FROM positions ORDER BY symbol").fetchall() == [
            ("INFY", 1, 185000), ("TCS", 2, 825000)]
    assert report["new_tables"]
    assert not Path(str(dst) + ".failed").exists()


def test_upgrade_current_preserves_rows_and_src(current_db, tmp_path):
    before_hash, before = sha(current_db), inspect(current_db)
    dst = tmp_path / "copy.db"
    report = upgrade_copy(current_db, dst)
    assert sha(current_db) == before_hash
    assert report["from"] == report["to"] == core.SCHEMA_VERSION
    assert report["row_counts_before"] == before["row_counts"]
    with closing(sqlite3.connect(dst)) as c:
        assert c.execute("SELECT value FROM settings WHERE key='cash'").fetchone()[0] == "4321"
        assert c.execute("SELECT value FROM settings WHERE key='custom'").fetchone()[0] == "x"
        assert c.execute("SELECT symbol FROM orders").fetchall() == [("RELIANCE",)]
        assert c.execute("SELECT event FROM audit_log").fetchall() == [("paper_order",)]


def test_upgrade_refuses_existing_dst_and_same_path(legacy_db, tmp_path):
    existing = tmp_path / "exists.db"
    existing.write_bytes(b"keep me")
    with pytest.raises(FileExistsError):
        upgrade_copy(legacy_db, existing)
    assert existing.read_bytes() == b"keep me"
    with pytest.raises(ValueError):
        upgrade_copy(legacy_db, legacy_db)


def test_upgrade_rejects_newer_schema(current_db, tmp_path):
    newer = tmp_path / "newer.db"
    with closing(sqlite3.connect(current_db)) as s, closing(sqlite3.connect(newer)) as d:
        s.backup(d)
        d.execute(f"PRAGMA user_version={core.SCHEMA_VERSION + 5}")
        d.commit()
    assert plan(newer)["newer_than_build"] is True
    with pytest.raises(MigrationFailed, match="newer"):
        upgrade_copy(newer, tmp_path / "x.db")


def test_failure_marks_dst_failed_and_leaves_src_unchanged(legacy_db, tmp_path, monkeypatch):
    def boom(self, path=None):
        raise sqlite3.OperationalError("simulated migration failure")
    monkeypatch.setattr(core.Store, "__init__", boom)
    before_hash, dst = sha(legacy_db), tmp_path / "bad.db"
    with pytest.raises(MigrationFailed, match="simulated"):
        upgrade_copy(legacy_db, dst)
    assert sha(legacy_db) == before_hash
    assert "simulated" in Path(str(dst) + ".failed").read_text()


def test_row_count_decrease_is_detected(legacy_db, tmp_path, monkeypatch):
    real_init = core.Store.__init__

    def lossy(self, path=None):
        real_init(self, path)
        with closing(sqlite3.connect(path)) as c:
            c.execute("DELETE FROM decisions")  # audit_log is append-only (S7); any table shows the check
            c.commit()
    monkeypatch.setattr(core.Store, "__init__", lossy)
    dst = tmp_path / "lossy.db"
    with pytest.raises(MigrationFailed, match="row counts decreased"):
        upgrade_copy(legacy_db, dst)
    assert Path(str(dst) + ".failed").exists()
