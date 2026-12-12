"""Release scripts: build excludes forbidden paths; setup refuses to touch an existing DB.
Windows PowerShell only; builds use `git archive HEAD` of this repo into a temp dir."""
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PS = shutil.which("powershell")
pytestmark = pytest.mark.skipif(not PS or sys.platform != "win32", reason="needs Windows PowerShell")

FORBIDDEN = re.compile(
    r"^(data|dist|backups|logs|tmp|\.venv)/|(^|/)node_modules/|(^|/)migration-backups/|\.premigrate-|nexus\.local\.env$|(^|/)\.env\.(?!example$)|\.(dpapi|sqlite)$|^docs/handover/screenshots/|\.(db|log|key|pem)$|(^|/)\.env$"
)


def ps(script, *args):
    return subprocess.run([PS, "-NoProfile", "-File", str(ROOT / "scripts" / script), *args],
                          capture_output=True, text=True, timeout=300)


def test_build_zip_excludes_forbidden(tmp_path):
    r = ps("build-release.ps1", "-OutDir", str(tmp_path))
    assert r.returncode == 0, r.stdout + r.stderr
    zips = list(tmp_path.glob("nexus-pro-*.zip"))
    assert len(zips) == 1
    names = zipfile.ZipFile(zips[0]).namelist()
    assert "backend/core.py" in names
    assert ".env.example" in names  # sanitized template ships
    assert not [n for n in names if FORBIDDEN.search(n)]
    assert all("\\" not in n for n in names)
    rel = json.loads((tmp_path / "RELEASE.json").read_text(encoding="utf-8-sig"))
    assert rel["schema_version"] >= 1 and len(rel["commit"]) == 40
    import hashlib
    assert (tmp_path / "SHA256SUMS").read_text().split()[0] == hashlib.sha256(zips[0].read_bytes()).hexdigest()


def test_build_dryrun_writes_nothing(tmp_path):
    out = tmp_path / "out"
    r = ps("build-release.ps1", "-OutDir", str(out), "-DryRun")
    assert r.returncode == 0, r.stderr
    assert not out.exists() and "DRYRUN" in r.stdout


def test_setup_refuses_existing_db(tmp_path):
    db = tmp_path / "nexus.db"
    db.write_bytes(b"precious")
    r = ps("setup-nexus.ps1", "-DryRun", "-DataDir", str(tmp_path), "-PythonExe", sys.executable)
    assert r.returncode == 3, r.stdout + r.stderr
    assert "nexus_migrate.py --target" in r.stdout
    assert db.read_bytes() == b"precious"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["nexus.db"]


def test_setup_fresh_dryrun_creates_empty_data_dir_only(tmp_path):
    # run from a copy: setup also scans <root>/data, and a dev checkout may hold a real DB there
    root = tmp_path / "root"
    (root / "scripts").mkdir(parents=True)
    shutil.copy(ROOT / "scripts" / "setup-nexus.ps1", root / "scripts")
    shutil.copy(ROOT / "requirements.txt", root)
    data = tmp_path / "data"
    r = subprocess.run([PS, "-NoProfile", "-File", str(root / "scripts" / "setup-nexus.ps1"), "-DryRun", "-DataDir", str(data),
                        "-PythonExe", sys.executable], capture_output=True, text=True, timeout=300,
                       env={k: v for k, v in os.environ.items() if k != "NEXUS_DATABASE_PATH"})
    assert r.returncode == 0, r.stdout + r.stderr
    assert data.is_dir() and not list(data.iterdir())
    assert "LOCKED" in r.stdout and "Not started" in r.stdout


def test_build_filters_secret_like_tracked_files(tmp_path):
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "backend").mkdir()
    shutil.copy(ROOT / "scripts" / "build-release.ps1", repo / "scripts")
    (repo / "backend" / "core.py").write_text("SCHEMA_VERSION = 1\n")
    bad = ["x.dpapi", "nexus.local.env", ".env.prod", "a.sqlite", "nexus.db.premigrate-1", "migration-backups/m.json"]
    for n in bad:
        f = repo / n
        f.parent.mkdir(exist_ok=True)
        f.write_text("x")
    run = lambda *a: subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True, capture_output=True)
    run("init", "-q")
    run("add", "-f", ".")
    run("commit", "-qm", "x")
    r = subprocess.run([PS, "-NoProfile", "-File", str(repo / "scripts" / "build-release.ps1"), "-OutDir", str(tmp_path / "o")],
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    names = zipfile.ZipFile(next((tmp_path / "o").glob("*.zip"))).namelist()
    assert names == ["backend/core.py"] or sorted(n for n in names if not n.startswith("scripts/")) == ["backend/core.py"]
