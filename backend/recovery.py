"""Exclusive process ownership, SQLite online backups, and verified restore."""

import argparse
from contextlib import closing
from datetime import UTC, datetime
from hashlib import file_digest
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
from time import time
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

BACKUP_NAME = re.compile(r"nexus-\d{8}T\d{6}-[0-9a-f]{8}\.sqlite\Z")


class DatabaseLock:
    def __init__(self, database):
        self.path = Path(database).resolve().with_suffix(".instance")

    def __enter__(self):
        self.handle = self.path.open("a+b")
        if self.handle.seek(0, os.SEEK_END) == 0:
            self.handle.write(b"\0")
            self.handle.flush()
        self.handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.handle.close()
            raise RuntimeError("Another Nexus backend already owns this database") from None
        return self

    def __exit__(self, *_args):
        self.handle.close()


class RecoverySettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    backup_hours: int = Field(0, ge=0, le=168)
    retain_backups: int = Field(7, ge=2, le=100)
    min_free_mb: int = Field(128, ge=1, le=4096)


def recovery_settings(store):
    with store.connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key='recovery_config'").fetchone()
    return RecoverySettings.model_validate_json(row[0]) if row else RecoverySettings()


def folder(path):
    return Path(path).resolve().parent / "backups"


def sha256_file(path):
    with path.open("rb") as handle:
        return file_digest(handle, "sha256").hexdigest()


def check_database(conn):
    if any(row[0] != "ok" for row in conn.execute("PRAGMA integrity_check")) or conn.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("Backup integrity or foreign-key check failed")
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='orders'").fetchone():
        raise ValueError("The backup is not a Nexus ledger")


def index_backups(path):
    directory = folder(path)
    result = []
    for file in sorted(directory.glob("nexus-*.sqlite.json"), reverse=True):
        if not BACKUP_NAME.fullmatch(file.name.removesuffix(".json")):
            continue
        try:
            item = json.loads(file.read_text(encoding="utf-8"))
            if item["name"] == file.name.removesuffix(".json") and (directory / item["name"]).is_file():
                result.append(item)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return result


def backup(path, *, keep=7, min_free_mb=128, label="manual"):
    path = Path(path).resolve()
    directory = folder(path)
    if shutil.disk_usage(path.parent).free < min_free_mb * 1024 ** 2 + path.stat().st_size * 2:
        raise ValueError("Insufficient free space for a verified SQLite backup")
    directory.mkdir(exist_ok=True)
    name = "nexus-" + datetime.now(UTC).strftime("%Y%m%dT%H%M%S-") + uuid4().hex[:8] + ".sqlite"
    destination = directory / name
    temporary = destination.with_suffix(".tmp")
    meta = destination.with_suffix(".sqlite.json")
    temporary_meta = meta.with_suffix(".tmp")
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=15)) as src:
            with closing(sqlite3.connect(temporary, timeout=15)) as dst:
                src.backup(dst, pages=100)
                dst.execute("PRAGMA journal_mode=DELETE")
                check_database(dst)
        checksum = sha256_file(temporary)
        result = {"name": name, "created": int(time()), "sha256": checksum, "bytes": temporary.stat().st_size, "label": label}
        temporary_meta.write_text(json.dumps(result), encoding="utf-8")
        temporary.replace(destination)
        temporary_meta.replace(meta)
        # pre-schema / pre-restore backups are safety nets: never pruned by routine retention
        for old in [item for item in index_backups(path) if not str(item.get("label", "")).startswith("pre-")][keep:]:
            target = directory / old["name"]
            target.unlink(missing_ok=True)
            target.with_suffix(".sqlite.json").unlink(missing_ok=True)
        return result
    finally:
        temporary.unlink(missing_ok=True)
        temporary_meta.unlink(missing_ok=True)


def restore_isolated(path, name):
    path = Path(path).resolve()
    if not BACKUP_NAME.fullmatch(name):
        raise ValueError("Invalid backup name")
    directory = folder(path)
    src = directory / name
    meta = next((item for item in index_backups(path) if item["name"] == name), None)
    if not meta or sha256_file(src) != meta.get("sha256"):
        raise ValueError("The backup is missing or the checksum does not match")
    if shutil.disk_usage(path.parent).free < src.stat().st_size * 2:
        raise ValueError("Insufficient free space for isolated restore")
    dest_dir = path.parent / "restores"
    dest_dir.mkdir(exist_ok=True)
    dest = dest_dir / (name.removesuffix(".sqlite") + "-verified-" + uuid4().hex[:8] + ".sqlite")
    try:
        with closing(sqlite3.connect(src.as_uri() + "?mode=ro", uri=True)) as source:
            check_database(source)
            with closing(sqlite3.connect(dest)) as output:
                source.backup(output)
                check_database(output)
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    return dest


def supersede_audit_checkpoints(path):
    """After the database is replaced by a restore/rollback, the external audit checkpoints describe a chain that no
    longer exists. Move them aside (kept for forensics) so verify_audit_chain checks only the restored generation."""
    log = Path(path).resolve().parent / "audit-checkpoints" / "checkpoints.jsonl"
    if not log.is_file():
        return None
    target = log.with_name(f"checkpoints.{datetime.now(UTC):%Y%m%dT%H%M%S%f}.superseded")
    os.replace(log, target)
    return str(target)


def restore_offline(path, name):
    path = Path(path).resolve()
    with DatabaseLock(path):
        verified = restore_isolated(path, name)
        prior = backup(path, label="pre-restore")
        with closing(sqlite3.connect(verified.as_uri() + "?mode=ro", uri=True)) as source:
            with closing(sqlite3.connect(path, timeout=15)) as output:
                source.backup(output)
                check_database(output)
        supersede_audit_checkpoints(path)
        return prior["name"]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("backup", "verify", "restore"))
    parser.add_argument("--database", default=os.environ.get("NEXUS_DATABASE_PATH", "data/nexus.db"))
    parser.add_argument("--name")
    args = parser.parse_args()
    if args.command == "backup":
        print(json.dumps(backup(args.database)))
    elif args.command == "verify":
        print(restore_isolated(args.database, args.name or ""))
    else:
        print("Pre-restore backup:", restore_offline(args.database, args.name or ""))


if __name__ == "__main__":
    main()
