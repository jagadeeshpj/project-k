"""Personal-laptop preservation + merge utility.

Default is a DRY RUN. ``--apply`` snapshots the personal DB, upgrades a staged copy, optionally merges
research history from an office DB, verifies that every personal row survived, then swaps atomically
(rolling back on any failure). Credentials and secret files are never written, only hashed before/after.
Never run against the real laptop from an agent session.
"""

import argparse
from contextlib import closing
from datetime import UTC, datetime
import hashlib
import inspect
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

OPEN_RUN_STATES = ("QUEUED", "RUNNING", "PAUSED")
# Tables the research merge may ever change. Everything else (orders, positions, settings, audit_log,
# trade plans, holdings, decisions, ...) must be byte-for-byte untouched by the merge.
MERGE_TABLES = ("research_runs", "historical_screen", "historical_findings", "historical_features",
                "shortlist_research", "news_stories", "news_items", "news_item_issuers", "news_story_issuers")
SECRET_PATTERNS = ("*.dpapi",)


class Refused(Exception):
    """A safety refusal: nothing was changed."""


def _mods():
    try:
        from backend import migration_safety, schema_migrate
    except ImportError as error:
        raise RuntimeError(f"required module missing: {error}") from error
    return schema_migrate, migration_safety


def _code_schema_version():
    from backend.core import SCHEMA_VERSION
    return SCHEMA_VERSION


def _q(name):
    return '"' + name.replace('"', '""') + '"'


def resolve_db(target):
    path = Path(target)
    if path.is_file():
        return path.resolve()
    for candidate in (path / "data" / "nexus.db", path / "nexus.db"):
        if candidate.is_file():
            return candidate.resolve()
    raise Refused(f"no nexus.db found under target {path} (this tool never creates a personal database)")


def secret_files(db, secrets_dir):
    found = {}
    folders = [db.parent]
    if secrets_dir:
        folders.append(Path(secrets_dir))
    elif os.environ.get("LOCALAPPDATA"):
        folders.append(Path(os.environ["LOCALAPPDATA"]) / "NexusPro")
    for folder in folders:
        if folder.is_dir():
            for pattern in SECRET_PATTERNS:
                for item in folder.glob(pattern):
                    found[str(item.resolve())] = _sha256(item)
    return found


def _sha256(path):
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _ro_uri(path):
    return Path(path).resolve().as_uri() + "?mode=ro"


def _backup_copy(src, dst):
    with closing(sqlite3.connect(_ro_uri(src), uri=True)) as source, closing(sqlite3.connect(dst)) as dest:
        source.backup(dest)


def _tables(conn, schema="main"):
    return [row[0] for row in conn.execute(
        f"SELECT name FROM {schema}.sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]


def _columns(conn, table, schema="main"):
    return [row[1] for row in conn.execute(f"PRAGMA {schema}.table_info({_q(table)})")]


def _counts(conn):
    return {table: conn.execute(f"SELECT count(*) FROM {_q(table)}").fetchone()[0] for table in _tables(conn)}


def _missing_rows(old, new, table, old_cols):
    """Count personal rows whose non-NULL values are not all present in the matching new row.

    Rows are matched by primary key (or rowid). NULLs in the old row may be backfilled by migrations
    (e.g. derived *_paise columns); any non-NULL value must survive unchanged.
    """
    pk = [row[1] for row in sorted(old.execute(f"PRAGMA table_info({_q(table)})"), key=lambda r: r[5]) if row[5]]
    key = [_q(c) for c in pk] or ["rowid"]
    select = ",".join(key + [_q(c) for c in old_cols])
    lookup = f"SELECT {','.join(_q(c) for c in old_cols)} FROM {_q(table)} WHERE " + " AND ".join(f"{k}=?" for k in key)
    missing = 0
    for row in old.execute(f"SELECT {select} FROM {_q(table)}"):
        found = new.execute(lookup, row[:len(key)]).fetchone()
        values = row[len(key):]
        if found is None or any(v is not None and v != f for v, f in zip(values, found)):
            missing += 1
    return missing


def _user_version(path):
    with closing(sqlite3.connect(_ro_uri(path), uri=True)) as conn:
        return conn.execute("PRAGMA user_version").fetchone()[0]


def server_owns(db):
    """True when a running backend holds the recovery.py ownership lock on this DB."""
    from backend.recovery import DatabaseLock
    if not db.with_suffix(".instance").exists():
        return False
    try:
        with DatabaseLock(db):
            return False
    except RuntimeError:
        return True


def check_refusals(db, office):
    if server_owns(db):
        raise Refused("target database is owned by a running Nexus server; stop it first")
    code = _code_schema_version()
    if _user_version(db) > code:
        raise Refused(f"target schema {_user_version(db)} is newer than this code ({code}); refusing to downgrade")
    if office is None:
        return
    office = Path(office)
    if not office.is_file():
        raise Refused(f"office database not found: {office}")
    if office.resolve() == db or (db.exists() and os.path.samefile(office, db)):
        raise Refused("office database and target database are the same file")
    if office.resolve().parent == db.parent and office.name == db.name:
        raise Refused("office database path equals the personal database path")
    if _user_version(office) > code:
        raise Refused(f"office schema {_user_version(office)} is newer than this code ({code}); upgrade the code first")


def _merge_one(conn, table, *, exclude=(), where="", select_override=None):
    main_cols, office_cols = _columns(conn, table), _columns(conn, table, "office")
    if not main_cols or not office_cols:
        return {"eligible": 0, "inserted": 0, "skipped": 0, "note": "table missing on one side"}
    cols = [c for c in main_cols if c in office_cols and c not in exclude]
    select = [(select_override or {}).get(c, f"o.{_q(c)}") for c in cols]
    base = f"FROM office.{_q(table)} o {where}"
    eligible = conn.execute(f"SELECT count(*) {base}").fetchone()[0]
    before = conn.total_changes
    conn.execute(f"INSERT OR IGNORE INTO main.{_q(table)}({','.join(_q(c) for c in cols)}) "
                 f"SELECT {','.join(select)} {base}")
    inserted = conn.total_changes - before
    return {"eligible": eligible, "inserted": inserted, "skipped": eligible - inserted}


def merge_research(stage, office_copy):
    """Merge research history with INSERT OR IGNORE on natural keys. Returns per-table counts."""
    open_states = ",".join(f"'{s}'" for s in OPEN_RUN_STATES)
    with closing(sqlite3.connect(stage)) as conn:
        conn.execute("ATTACH DATABASE ? AS office", (str(office_copy),))
        before = _counts(conn)
        report = {}
        conn.execute("BEGIN")
        have = set(_tables(conn)) & set(_tables(conn, "office"))
        if "research_runs" in have:
            conn.execute(f"CREATE TEMP TABLE new_runs AS SELECT id FROM office.research_runs "
                         f"WHERE state NOT IN ({open_states}) AND id NOT IN (SELECT id FROM main.research_runs)")
            report["research_runs"] = _merge_one(conn, "research_runs", where="WHERE o.id IN (SELECT id FROM new_runs)")
            for table in ("historical_screen", "historical_findings"):
                if table in have:
                    report[table] = _merge_one(conn, table, where="WHERE o.run_id IN (SELECT id FROM new_runs)")
        if "historical_features" in have:
            report["historical_features"] = _merge_one(conn, "historical_features")
        if "shortlist_research" in have:
            report["shortlist_research"] = _merge_one(
                conn, "shortlist_research", exclude=("id",), where="WHERE o.state IN ('DONE','DROPPED','FAILED')")
        if {"news_stories", "news_items"} <= have:
            conn.execute("CREATE TEMP TABLE new_stories AS SELECT id FROM office.news_stories "
                         "WHERE story_key NOT IN (SELECT story_key FROM main.news_stories WHERE story_key IS NOT NULL)")
            conn.execute("CREATE TEMP TABLE new_items AS SELECT id FROM office.news_items o WHERE NOT EXISTS "
                         "(SELECT 1 FROM main.news_items m WHERE m.source IS o.source AND m.guid IS o.guid)")
            report["news_stories"] = _merge_one(conn, "news_stories", exclude=("id",))
            story_map = ("(SELECT m.id FROM office.news_stories os JOIN main.news_stories m ON m.story_key=os.story_key "
                         "WHERE os.id=o.story_id)")
            report["news_items"] = _merge_one(conn, "news_items", exclude=("id",), select_override={"story_id": story_map})
            if "news_item_issuers" in have:
                item_map = ("(SELECT m.id FROM office.news_items oi JOIN main.news_items m "
                            "ON m.source IS oi.source AND m.guid IS oi.guid WHERE oi.id=o.item_id)")
                report["news_item_issuers"] = _merge_one(
                    conn, "news_item_issuers", select_override={"item_id": item_map},
                    where="WHERE o.item_id IN (SELECT id FROM new_items)")
            if "news_story_issuers" in have:
                story_id_map = ("(SELECT m.id FROM office.news_stories os JOIN main.news_stories m "
                                "ON m.story_key=os.story_key WHERE os.id=o.story_id)")
                report["news_story_issuers"] = _merge_one(
                    conn, "news_story_issuers", select_override={"story_id": story_id_map},
                    where="WHERE o.story_id IN (SELECT id FROM new_stories)")
        conn.commit()
        after = _counts(conn)
    changed = sorted(t for t in after if after[t] != before.get(t) and t not in MERGE_TABLES)
    if changed:
        raise RuntimeError(f"research merge changed non-research tables: {changed}")
    return report


def verify_preserved(original, stage):
    """Every personal row must still be present, unchanged, in the staged DB."""
    problems = []
    with closing(sqlite3.connect(_ro_uri(original), uri=True)) as old, closing(sqlite3.connect(stage)) as new:
        if new.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            problems.append("integrity_check failed")
        new_tables = set(_tables(new))
        for table in _tables(old):
            if table not in new_tables:
                problems.append(f"table dropped: {table}")
                continue
            old_cols, new_cols = _columns(old, table), _columns(new, table)
            if not set(old_cols) <= set(new_cols):
                problems.append(f"columns dropped in {table}")
                continue
            old_n = old.execute(f"SELECT count(*) FROM {_q(table)}").fetchone()[0]
            new_n = new.execute(f"SELECT count(*) FROM {_q(table)}").fetchone()[0]
            if new_n < old_n:
                problems.append(f"{table}: rows decreased {old_n} -> {new_n}")
            elif missed := _missing_rows(old, new, table, old_cols):
                problems.append(f"{table}: {missed} personal row(s) missing or changed")
    return problems


def _stage(db, office, work):
    """Build the upgraded (and optionally merged) staged copy in `work`; return (stage_path, merge_report)."""
    schema_migrate, _ = _mods()
    work.mkdir(parents=True, exist_ok=True)
    stage = work / "personal-upgraded.db"
    result = schema_migrate.upgrade_copy(str(db), str(stage))  # read-only on db; Store() backups land in `work`
    if isinstance(result, dict) and result.get("ok") is False:
        raise RuntimeError(f"upgrade_copy failed: {result}")
    merge = None
    if office:
        office_copy = work / "office-copy.db"
        _backup_copy(office, office_copy)
        merge = merge_research(stage, office_copy)
    problems = verify_preserved(db, stage)
    if problems:
        raise RuntimeError("staged database failed verification: " + "; ".join(problems))
    return stage, merge


def _post_verify(db, expected_counts):
    with closing(sqlite3.connect(db)) as conn:
        if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("post-swap integrity_check failed")
        counts = _counts(conn)
    bad = {t: (n, counts.get(t)) for t, n in expected_counts.items() if counts.get(t) != n}
    if bad:
        raise RuntimeError(f"post-swap row counts differ from verified stage: {bad}")


def _aside_paths(db, tag):
    return [(db.with_name(db.name + s), db.with_name(db.name + s + f".premigrate-{tag}")) for s in ("", "-wal", "-shm")]


def _swap(db, stage, tag):
    moved = []
    try:
        for src, dst in _aside_paths(db, tag):
            if src.exists():
                os.replace(src, dst)
                moved.append((src, dst))
        os.replace(stage, db)
    except BaseException:
        _restore_aside(db, moved, stage_placed=False)
        raise
    return moved


def _restore_aside(db, moved, stage_placed=True):
    """Undo a swap. Only the new DB (once placed) and files we moved aside are touched."""
    if stage_placed:
        for suffix in ("", "-wal", "-shm"):
            db.with_name(db.name + suffix).unlink(missing_ok=True)
    for src, dst in moved:
        os.replace(dst, src)


def _drop_new_sidecars(db, existed):
    """Read-only opens of a WAL database leave empty -wal/-shm files; remove the ones we caused."""
    for suffix, was_there in existed.items():
        side = db.with_name(db.name + suffix)
        try:
            if not was_there and side.exists() and (suffix == "-shm" or side.stat().st_size == 0):
                side.unlink()
        except OSError:
            pass


def run(target, *, office=None, **options):
    watched = []
    for candidate in (lambda: resolve_db(target), lambda: Path(office).resolve()):
        try:
            path = candidate()
            watched.append((path, {s: path.with_name(path.name + s).exists() for s in ("-wal", "-shm")}))
        except (Refused, TypeError, OSError):
            pass
    try:
        return _run(target, office, **options)
    finally:
        for path, existed in watched:
            _drop_new_sidecars(path, existed)


def _run(target, office, *, apply=False, secrets_dir=None, allow_temp_snapshot=False):
    report = {"mode": "apply" if apply else "dry-run", "ok": False, "refused": None, "target": None,
              "office": str(office) if office else None, "steps": [], "merge": None, "rolled_back": False,
              "snapshot": None, "secrets": {}, "error": None}
    steps = report["steps"]
    try:
        db = resolve_db(target)
        report["target"] = str(db)
        check_refusals(db, office)
        steps.append("refusal checks passed")
        schema_migrate, safety = _mods()
        info = schema_migrate.inspect(str(db))
        if not info.get("is_nexus"):
            raise Refused("target is not a Nexus database")
        report["inspect"] = info
        report["plan"] = schema_migrate.plan(str(db))
        secrets_before = secret_files(db, secrets_dir)
        # Presence only: contents (and hashes) of credential files are never reported.
        report["secrets"] = {path: {"present": True, "unchanged": True} for path in secrets_before}
        report["secrets_present"] = {"beside_db": any(Path(p).parent == db.parent for p in secrets_before),
                                     "secrets_dir": any(Path(p).parent != db.parent for p in secrets_before)}
    except Refused as error:
        report["refused"] = str(error)
        return report
    except Exception as error:  # boundary: report instead of traceback
        report["error"] = f"{type(error).__name__}: {error}"
        return report

    tag = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    work_root = db.parent if apply else Path(tempfile.mkdtemp(prefix="nexus-migrate-dry-"))
    work = work_root / f".migrate-stage-{tag}"
    lock, moved = None, []
    try:
        if apply:
            from backend.recovery import DatabaseLock
            try:
                lock = DatabaseLock(db).__enter__()
            except RuntimeError:
                raise Refused("target database is owned by a running Nexus server; stop it first") from None
            steps.append("ownership lock acquired")
            options = {"allow_temp": True} if allow_temp_snapshot else {}
            if "extra_secret_paths" in inspect.signature(safety.snapshot).parameters:
                options["extra_secret_paths"] = list(secrets_before)
            manifest = safety.snapshot(str(db), str(db.parent / "migration-backups" / tag), **options)
            check = safety.verify(manifest)
            # presence only: no hash of any secret file in the report
            report["snapshot"] = {**manifest, "secrets": [{"name": item.get("name")} for item in manifest.get("secrets", [])]}
            if not check.get("ok"):
                raise RuntimeError(f"snapshot verification failed: {check.get('problems')}")
            steps.append("snapshot taken and verified")
        stage, merge = _stage(db, office, work)
        report["merge"] = merge
        steps.append("staged copy upgraded" + (" and research merged" if office else "") + ", all personal rows verified")
        if apply:
            with closing(sqlite3.connect(stage)) as conn:
                expected = _counts(conn)
            moved = _swap(db, stage, tag)
            steps.append("atomic swap done (previous DB kept as *.premigrate-" + tag + ")")
            _post_verify(db, expected)
            if secret_files(db, secrets_dir) != secrets_before:
                raise RuntimeError("secret files changed during migration")
            steps.append("post-verify passed; secret files byte-identical")
        else:
            steps.append("dry run: nothing written to the target")
        report["ok"] = True
    except Refused as error:
        report["refused"] = str(error)
    except Exception as error:
        report["error"] = f"{type(error).__name__}: {error}"
        if moved:
            _restore_aside(db, moved)
            report["rolled_back"] = True
            steps.append("rolled back to the pre-migration database")
    finally:
        if lock:
            lock.__exit__()
        shutil.rmtree(work, ignore_errors=True)
        if not apply:
            shutil.rmtree(work_root, ignore_errors=True)
    after = secret_files(db, secrets_dir)
    for path in report["secrets"]:
        report["secrets"][path]["unchanged"] = after.get(path) == secrets_before[path]
    return report


def render(report):
    lines = [f"Nexus personal migration - {report['mode'].upper()}", f"Target: {report['target']}"]
    if report["office"]:
        lines.append(f"Research source (read-only): {report['office']}")
    for step in report["steps"]:
        lines.append(f"  - {step}")
    if report.get("plan"):
        lines.append(f"Schema plan: {json.dumps(report['plan'])}")
    if report["merge"]:
        lines.append("Research merge (eligible / inserted / skipped):")
        for table, row in report["merge"].items():
            lines.append(f"  {table}: {row['eligible']} / {row['inserted']} / {row['skipped']}")
    for path, row in report["secrets"].items():
        lines.append(f"Secret file {path}: present, {'unchanged' if row['unchanged'] else 'CHANGED'}")
    if report.get("secrets_present") is not None:
        lines.append("Credentials beside DB: " + ("present" if report["secrets_present"]["beside_db"] else "absent")
                     + "; in NexusPro secrets dir: " + ("present" if report["secrets_present"]["secrets_dir"] else "absent")
                     + " (never read, written or imported)")
    if report["refused"]:
        lines.append(f"REFUSED: {report['refused']}")
    if report["error"]:
        lines.append(f"FAILED: {report['error']}" + (" (rolled back)" if report["rolled_back"] else ""))
    lines.append("RESULT: " + ("OK" if report["ok"] else "NOT APPLIED"))
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--target", required=True, help="personal install dir (or the nexus.db file)")
    parser.add_argument("--apply", action="store_true", help="perform the migration (default is a dry run)")
    parser.add_argument("--import-research-from", dest="office", help="office nexus.db to merge research history from")
    parser.add_argument("--secrets-dir", help="folder with *.dpapi secrets (default %%LOCALAPPDATA%%\\NexusPro)")
    parser.add_argument("--json", action="store_true", help="print only the JSON report")
    parser.add_argument("--report-file", help="also write the JSON report here")
    args = parser.parse_args(argv)
    report = run(args.target, office=args.office, apply=args.apply, secrets_dir=args.secrets_dir)
    payload = json.dumps(report, indent=2, default=str)
    print(payload if args.json else render(report) + "\n\n" + payload)
    if args.report_file:
        Path(args.report_file).write_text(payload, encoding="utf-8")
    return 0 if report["ok"] else 2 if report["refused"] else 1


if __name__ == "__main__":
    sys.exit(main())
