"""nexus_migrate: temp 'personal' and 'office' installs only. using the real schema_migrate/migration_safety."""

from contextlib import closing
import hashlib
from pathlib import Path
import shutil
import sqlite3
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import nexus_migrate as nm  # noqa: E402
from backend.core import SCHEMA_VERSION, Store  # noqa: E402
from backend.news_store import SCHEMA as NEWS_SCHEMA  # noqa: E402
from backend.shortlist_research import SCHEMA as SHORTLIST_SCHEMA  # noqa: E402
from backend.recovery import DatabaseLock  # noqa: E402

SECRET = b"\x01\x02dpapi-secret-bytes\xff"


def run(*args, **kwargs):
    kwargs.setdefault("allow_temp_snapshot", True)  # pytest tmp dirs live under the OS temp folder
    return nm.run(*args, **kwargs)


def sql(path, statements):
    with closing(sqlite3.connect(path)) as conn:
        for statement in statements:
            conn.execute(*statement) if isinstance(statement, tuple) else conn.execute(statement)
        conn.commit()


def dump(path):
    with closing(sqlite3.connect(nm._ro_uri(path), uri=True)) as conn:
        return {t: sorted(map(tuple, conn.execute(f"SELECT * FROM {nm._q(t)}")), key=repr) for t in nm._tables(conn)}


def preserved(old_rows, new_rows):
    """Every old row is in new_rows; migrations may only backfill NULL columns / add columns."""
    return all(any(all(o is None or o == n for o, n in zip(old, new)) for new in new_rows) for old in old_rows)


def tree_hash(root):
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(Path(root).rglob("*")) if p.is_file()}


@pytest.fixture
def installs(tmp_path):
    personal, office, secrets = tmp_path / "personal", tmp_path / "office", tmp_path / "secrets"
    for folder in (personal / "data", office / "data", secrets):
        folder.mkdir(parents=True)
    pdb, odb = personal / "data" / "nexus.db", office / "data" / "nexus.db"
    Store(str(pdb)), Store(str(odb))
    for path in (pdb, odb):  # news/shortlist tables are created by their modules, not Store()
        with closing(sqlite3.connect(path)) as conn:
            conn.executescript(NEWS_SCHEMA + SHORTLIST_SCHEMA)
    sql(pdb, [
        "INSERT INTO settings VALUES('owner','personal')",
        "INSERT INTO positions(symbol,quantity,average_price,updated_at) VALUES('TCS',10,3500.0,'t')",
        "INSERT INTO orders(symbol,side,quantity,price,fee,status,created_at) VALUES('TCS','BUY',10,3500,1,'FILLED','t')",
        "INSERT INTO audit_log(event,detail,created_at) VALUES('mine','x','t')",
        "INSERT INTO research_runs(id,state,created,expires,settings) VALUES('p1','COMPLETE',1,2,'{\"mode\":\"batch\"}')",
        "INSERT INTO news_stories(story_key,title) VALUES('k-shared','shared')",
        "INSERT INTO news_stories(story_key,title) VALUES('k-mine','mine')",
        "INSERT INTO news_items(story_id,source,guid,title) VALUES(2,'s','g-mine','mine')",
    ])
    sql(odb, [
        "INSERT INTO settings VALUES('owner','office')",
        "INSERT INTO positions(symbol,quantity,average_price,updated_at) VALUES('INFY',99,1.0,'t')",
        "INSERT INTO orders(symbol,side,quantity,price,fee,status,created_at) VALUES('INFY','SELL',1,1,1,'FILLED','t')",
        "INSERT INTO audit_log(event,detail,created_at) VALUES('office','x','t')",
        "INSERT INTO research_runs(id,state,created,expires,settings) VALUES('p1','COMPLETE',1,2,'{\"mode\":\"office\"}')",
        "INSERT INTO research_runs(id,state,created,expires,settings) VALUES('o1','COMPLETE',1,2,'{\"mode\":\"batch\"}')",
        "INSERT INTO research_runs(id,state,created,expires,settings) VALUES('o-open','RUNNING',1,2,'{\"mode\":\"batch\"}')",
        "INSERT INTO historical_screen(run_id,symbol,instrument_key,name) VALUES('o1','AAA','k','AAA')",
        "INSERT INTO historical_screen(run_id,symbol,instrument_key,name) VALUES('p1','BBB','k','BBB')",
        "INSERT INTO historical_findings(run_id,symbol,started,state) VALUES('o1','AAA',1,'DONE')",
        "INSERT INTO shortlist_research(symbol,horizon,fingerprint,state) VALUES('AAA','1d','f','DONE')",
        "INSERT INTO shortlist_research(symbol,horizon,fingerprint,state) VALUES('BBB','1d','f','QUEUED')",
        "INSERT INTO news_stories(story_key,title) VALUES('k-office','office story')",
        "INSERT INTO news_stories(story_key,title) VALUES('k-shared','shared')",
        "INSERT INTO news_items(story_id,source,guid,title) VALUES(1,'s','g-office','office item')",
        "INSERT INTO news_item_issuers VALUES(1,'AAA','INE000A')",
    ])
    (personal / "data" / "upstox-market.dpapi").write_bytes(SECRET)
    (secrets / "ai-openai.dpapi").write_bytes(SECRET + b"2")
    return personal, pdb, odb, secrets


def test_dry_run_writes_nothing(installs):
    personal, pdb, odb, secrets = installs
    before = (tree_hash(personal), tree_hash(secrets), tree_hash(odb.parent))
    report = run(str(personal), office=str(odb), secrets_dir=str(secrets))
    assert report["ok"] and report["mode"] == "dry-run"
    assert report["merge"]["research_runs"]["inserted"] == 1
    assert (tree_hash(personal), tree_hash(secrets), tree_hash(odb.parent)) == before
    assert "RESULT: OK" in nm.render(report)


def test_apply_preserves_personal_and_merges_only_research(installs):
    personal, pdb, odb, secrets = installs
    old = dump(pdb)
    office_before = tree_hash(odb.parent)
    report = run(str(personal), office=str(odb), apply=True, secrets_dir=str(secrets))
    assert report["ok"], report
    new = dump(pdb)
    for table, rows in old.items():
        assert preserved(rows, new[table]), table
    for table in ("orders", "positions", "settings", "audit_log"):
        assert len(new[table]) == len(old[table]), table
    assert all(path_info["unchanged"] for path_info in report["secrets"].values())
    assert (personal / "data" / "upstox-market.dpapi").read_bytes() == SECRET
    assert (secrets / "ai-openai.dpapi").read_bytes() == SECRET + b"2"
    assert tree_hash(odb.parent) == office_before
    with closing(sqlite3.connect(pdb)) as conn:
        assert {r[0] for r in conn.execute("SELECT id FROM research_runs")} == {"p1", "o1"}
        assert conn.execute("SELECT settings FROM research_runs WHERE id='p1'").fetchone()[0] == '{"mode":"batch"}'
        assert conn.execute("SELECT count(*) FROM historical_screen").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM historical_findings").fetchone()[0] == 1
        assert [r[0] for r in conn.execute("SELECT symbol FROM shortlist_research")] == ["AAA"]
        assert {r[0] for r in conn.execute("SELECT story_key FROM news_stories")} == {"k-shared", "k-mine", "k-office"}
        row = conn.execute("SELECT s.story_key FROM news_items i JOIN news_stories s ON s.id=i.story_id "
                           "WHERE i.guid='g-office'").fetchone()
        assert row[0] == "k-office"
        issuer = conn.execute("SELECT i.guid FROM news_item_issuers x JOIN news_items i ON i.id=x.item_id").fetchone()
        assert issuer[0] == "g-office"
    assert report["snapshot"] and Path(report["snapshot"]["backup"]).is_file()


def test_apply_without_import_changes_no_research(installs):
    personal, pdb, odb, secrets = installs
    assert run(str(personal), apply=True, secrets_dir=str(secrets))["ok"]
    assert [r[0] for r in dump(pdb)["research_runs"]] == ["p1"]


def test_refuses_same_file(installs):
    personal, pdb, odb, secrets = installs
    report = run(str(personal), office=str(pdb), apply=True, secrets_dir=str(secrets))
    assert not report["ok"] and "same file" in report["refused"]


def test_refuses_office_newer_schema(installs):
    personal, pdb, odb, secrets = installs
    sql(odb, [f"PRAGMA user_version={SCHEMA_VERSION + 5}"])
    before = tree_hash(personal)
    report = run(str(personal), office=str(odb), apply=True, secrets_dir=str(secrets))
    assert "newer than this code" in report["refused"]
    assert tree_hash(personal) == before


def test_refuses_target_newer_schema(installs):
    personal, pdb, odb, secrets = installs
    sql(pdb, [f"PRAGMA user_version={SCHEMA_VERSION + 1}"])
    assert "downgrade" in run(str(personal), apply=True, secrets_dir=str(secrets))["refused"]


def test_refuses_when_server_owns_db(installs):
    personal, pdb, odb, secrets = installs
    before = dump(pdb)
    with DatabaseLock(pdb):
        report = run(str(personal), office=str(odb), apply=True, secrets_dir=str(secrets))
    assert "running Nexus server" in report["refused"]
    assert dump(pdb) == before


def test_refuses_missing_target(tmp_path):
    report = run(str(tmp_path / "nothing"))
    assert "never creates" in report["refused"]


def test_cli_exit_codes(installs, capsys):
    personal, pdb, odb, secrets = installs
    assert nm.main(["--target", str(personal), "--secrets-dir", str(secrets), "--json"]) == 0
    assert nm.main(["--target", str(personal), "--import-research-from", str(pdb)]) == 2


@pytest.mark.parametrize("stage_failure", ["merge", "post_verify"])
def test_failure_rolls_back(installs, monkeypatch, stage_failure):
    personal, pdb, odb, secrets = installs
    before = dump(pdb)
    secret_before = tree_hash(personal / "data")["upstox-market.dpapi"]

    def boom(*_args, **_kwargs):
        raise RuntimeError("injected")

    monkeypatch.setattr(nm, "merge_research" if stage_failure == "merge" else "_post_verify", boom)
    report = run(str(personal), office=str(odb), apply=True, secrets_dir=str(secrets))
    assert not report["ok"] and "injected" in report["error"]
    assert report["rolled_back"] is (stage_failure == "post_verify")
    assert dump(pdb) == before
    assert tree_hash(personal / "data")["upstox-market.dpapi"] == secret_before
    assert not list((personal / "data").glob("*premigrate*")) and not list((personal / "data").glob(".migrate-stage-*"))
    assert report["secrets"] and all(row["unchanged"] and "sha256" not in row for row in report["secrets"].values())


def test_restore_aside_keeps_unmoved_wal(tmp_path, monkeypatch):
    db = tmp_path / "nexus.db"
    db.write_bytes(b"db")
    wal = tmp_path / "nexus.db-wal"
    wal.write_bytes(b"live-wal")
    real = nm.os.replace

    def flaky(src, dst):
        if str(src).endswith("-wal"):
            raise OSError("locked")
        return real(src, dst)

    monkeypatch.setattr(nm.os, "replace", flaky)
    with pytest.raises(OSError):
        nm._swap(db, tmp_path / "stage.db", "t")
    assert wal.read_bytes() == b"live-wal" and db.read_bytes() == b"db"


def test_report_has_no_secret_hashes(installs, capsys, tmp_path):
    personal, pdb, odb, secrets = installs
    out = tmp_path / "report.json"
    argv = ["--target", str(personal), "--secrets-dir", str(secrets), "--apply", "--json", "--report-file", str(out)]
    monkey_run = nm.run
    nm.run = lambda *a, **k: monkey_run(*a, allow_temp_snapshot=True, **k)
    try:
        assert nm.main(argv) == 0
    finally:
        nm.run = monkey_run
    text = capsys.readouterr().out + out.read_text(encoding="utf-8")
    for secret in (personal / "data" / "upstox-market.dpapi", secrets / "ai-openai.dpapi"):
        assert hashlib.sha256(secret.read_bytes()).hexdigest() not in text


def test_apply_leaves_every_other_personal_file_untouched(installs):
    # extra databases, existing backups, settings files and credentials in the personal install must survive byte-for-byte
    personal, pdb, odb, secrets = installs
    (personal / "data" / "backups").mkdir()
    (personal / "data" / "backups" / "nexus-2026-01-01.db").write_bytes(b"old backup")
    (personal / "data" / "archive.db").write_bytes(b"another personal db")
    (personal / "nexus.local.env").write_text("NEXUS_PORT=8001\n")
    (personal / "config.json").write_text('{"theme":"dark"}')
    keep = {k: v for k, v in tree_hash(personal).items() if not k.startswith(("data\\nexus.db", "data/nexus.db"))}
    secrets_before = tree_hash(secrets)
    report = run(str(personal), office=str(odb), apply=True, secrets_dir=str(secrets))
    assert report["ok"], report
    after = tree_hash(personal)
    for name, digest in keep.items():
        assert after.get(name) == digest, name  # present and unchanged
    assert tree_hash(secrets) == secrets_before
