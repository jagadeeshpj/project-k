"""Pre-migration snapshot, verification and verified rollback of a Nexus database and its secret files."""

from contextlib import closing
from datetime import UTC, datetime
import getpass
import json
import os
import platform
from pathlib import Path
import shutil
import sqlite3
import tempfile
from uuid import uuid4

from backend.recovery import DatabaseLock, backup, check_database, sha256_file, supersede_audit_checkpoints

# Credential files that live beside the database (DPAPI token store, env/key material).
SECRET_PATTERNS = ("*.dpapi", "*.secret", "*.token", "*.key", "*.pem", ".env")


def _stats(conn):
    names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    counts = {n: conn.execute(f'SELECT COUNT(*) FROM "{n.replace(chr(34), chr(34) * 2)}"').fetchone()[0] for n in names}
    return counts, conn.execute("PRAGMA user_version").fetchone()[0]


def _ro(path):
    return sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True, timeout=15)


def _atomic_copy(src, dest):
    dest = Path(dest)
    temporary = dest.with_name(f".{dest.name}.{uuid4().hex[:8]}.tmp")
    try:
        shutil.copyfile(src, temporary)
        os.replace(temporary, dest)
    finally:
        temporary.unlink(missing_ok=True)


def _default_extra():
    base = os.environ.get("LOCALAPPDATA")  # where upstox_secret.WindowsTokenStore keeps DPAPI files
    return sorted((Path(base) / "NexusPro").glob("*.dpapi")) if base else []


def _plain(name):
    return isinstance(name, str) and name not in ("", ".", "..") and Path(name).name == name and "/" not in name and "\\" not in name


def _safe_target(item, db):
    """Restore target from a (possibly tampered) manifest, or None if outside db folder / NexusPro."""
    target = Path(item["path"]) if item["path"] else db.parent / item["name"]
    roots = [db.parent] + ([Path(os.environ["LOCALAPPDATA"]) / "NexusPro"] if os.environ.get("LOCALAPPDATA") else [])
    resolved = target.resolve()
    return target if _plain(item["name"]) and resolved.name == item["name"] and any(r.resolve() in resolved.parents for r in roots) else None


def _owner():
    return {"machine": platform.node(), "user": getpass.getuser()}


def snapshot(db_path, dest_dir, *, allow_temp=False, extra_secret_paths=None):
    db = Path(db_path).resolve()
    dest = Path(dest_dir).resolve()
    if not db.is_file():
        raise FileNotFoundError(f"Database not found: {db}")
    if dest in (db, db.parent):
        raise ValueError("Snapshot destination must not be the database's own path or folder")
    if not allow_temp and Path(tempfile.gettempdir()).resolve() in (dest, *dest.parents):
        raise ValueError("Snapshot destination is in a temporary location that may be cleaned")
    snap = dest / ("snapshot-" + datetime.now(UTC).strftime("%Y%m%dT%H%M%S-") + uuid4().hex[:8])
    (snap / "secrets").mkdir(parents=True)
    target = snap / "nexus.sqlite"
    with closing(_ro(db)) as src, closing(sqlite3.connect(target, timeout=15)) as out:
        src.backup(out, pages=100)  # consistent copy even with an active, uncheckpointed WAL
        out.execute("PRAGMA journal_mode=DELETE")
        check_database(out)
        counts, version = _stats(out)
    beside = sorted({p for pat in SECRET_PATTERNS for p in db.parent.glob(pat) if p.is_file()})
    extras = _default_extra() if extra_secret_paths is None else extra_secret_paths
    extras = sorted({Path(p).resolve() for p in extras if Path(p).is_file()} - set(beside))
    secrets = []
    for i, (path, absolute) in enumerate([(p, None) for p in beside] + [(p, str(p)) for p in extras]):
        file = f"{i}-{path.name}"
        shutil.copy2(path, snap / "secrets" / file)
        secrets.append({"name": path.name, "file": file, "path": absolute, "sha256": sha256_file(path)})
    manifest = {
        "created": datetime.now(UTC).isoformat(), "source_db": str(db), "snapshot_dir": str(snap),
        "backup": str(target), "sha256": sha256_file(target), "bytes": target.stat().st_size,
        "row_counts": counts, "user_version": version, "secrets": secrets, "owner": _owner(),
    }
    (snap / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    manifest["manifest_path"] = str(snap / "manifest.json")
    return manifest


def _load(manifest):
    return manifest if isinstance(manifest, dict) else json.loads(Path(manifest).read_text(encoding="utf-8"))


def verify(manifest):
    manifest = _load(manifest)
    problems = []
    backup_file = Path(manifest["backup"])
    if not backup_file.is_file():
        return {"ok": False, "problems": ["backup file missing"]}
    if sha256_file(backup_file) != manifest["sha256"]:
        problems.append("backup checksum mismatch")
    else:  # only open a file whose bytes are what we wrote
        try:
            with closing(_ro(backup_file)) as conn:
                check_database(conn)
                counts, version = _stats(conn)
            if counts != manifest["row_counts"]:
                problems.append("row counts differ from manifest")
            if version != manifest["user_version"]:
                problems.append("user_version differs from manifest")
        except (sqlite3.Error, ValueError) as error:
            problems.append(f"database check failed: {error}")
    for item in manifest["secrets"]:
        if not (_plain(item["name"]) and _plain(item["file"])):
            problems.append(f"unsafe secret entry: {item['name']!r}")
            continue
        copy = Path(manifest["snapshot_dir"]) / "secrets" / item["file"]
        if not copy.is_file():
            problems.append(f"secret copy missing: {item['name']}")
        elif sha256_file(copy) != item["sha256"]:
            problems.append(f"secret checksum mismatch: {item['name']}")
    return {"ok": not problems, "problems": problems}


def rollback(manifest, db_path):
    manifest = _load(manifest)
    db = Path(db_path).resolve()
    if db == Path(manifest["backup"]).resolve():
        raise ValueError("Cannot roll back onto the snapshot itself")
    with DatabaseLock(db):  # RuntimeError if a running server owns the database
        result = verify(manifest)
        if not result["ok"]:
            raise ValueError("Snapshot failed verification: " + "; ".join(result["problems"]))
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S-") + uuid4().hex[:8]
        pre = Path(manifest["snapshot_dir"]) / f"pre-rollback-{stamp}"
        (pre / "secrets").mkdir(parents=True)
        report = {"pre_rollback_dir": str(pre), "pre_rollback_db": None, "restored_secrets": [], "kept_current": [], "warnings": []}
        if db.is_file():
            try:
                report["pre_rollback_db"] = str(db.parent / "backups" / backup(db, label="pre-rollback")["name"])
            except Exception:  # corrupt/non-Nexus target is exactly when rollback is needed: keep raw bytes
                for suffix in ("", "-wal", "-shm"):  # uncheckpointed WAL data lives outside the main file
                    if Path(str(db) + suffix).is_file():
                        shutil.copy2(str(db) + suffix, pre / (db.name + suffix))
                report["pre_rollback_db"] = str(pre / db.name)
        same_owner = manifest.get("owner") == _owner()
        targets = []
        for item in manifest["secrets"]:
            target = _safe_target(item, db)
            if target:
                targets.append((item, target))
            else:
                report["warnings"].append(f"secret skipped, target outside allowed folders: {item['name']}")
        for item, target in targets:
            if target.is_file():
                shutil.copy2(target, pre / "secrets" / item["file"])
        # stage everything first so the original is untouched until every copy is ready
        staged = db.with_name(f".{db.name}.{uuid4().hex[:8]}.restore")
        try:
            shutil.copyfile(manifest["backup"], staged)
            with closing(_ro(staged)) as conn:
                check_database(conn)
            aside = []
            for suffix in ("-wal", "-shm"):  # stale WAL would corrupt the restored file
                side = Path(str(db) + suffix)
                if side.exists():
                    moved = side.with_name(side.name + ".pre-rollback")
                    os.replace(side, moved)
                    aside.append((side, moved))
            try:
                os.replace(staged, db)
            except OSError:
                for side, moved in aside:
                    os.replace(moved, side)
                raise
            for _side, moved in aside:
                moved.unlink(missing_ok=True)
            report["audit_checkpoints_superseded"] = supersede_audit_checkpoints(db)
        finally:
            staged.unlink(missing_ok=True)
        if same_owner:
            for item, target in targets:  # never overwrite an existing credential (protocol §1); restore only missing ones
                if target.exists():
                    if sha256_file(target) != item["sha256"]:
                        report["kept_current"].append(str(target))
                        report["warnings"].append(f"credential kept current (differs from snapshot, not overwritten): {target}")
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                _atomic_copy(Path(manifest["snapshot_dir"]) / "secrets" / item["file"], target)
                report["restored_secrets"].append(str(target))
        elif targets:  # DPAPI blobs only decrypt for the same Windows user on the same machine
            report["warnings"].append("secrets not restored: snapshot taken by %s, current owner is %s" % (manifest.get("owner"), _owner()))
        with closing(_ro(db)) as conn:
            check_database(conn)
            counts, version = _stats(conn)
        report["ok"] = counts == manifest["row_counts"] and version == manifest["user_version"]
        report["sha256"] = sha256_file(db)
        return report
