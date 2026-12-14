import subprocess
import sys
from pathlib import Path

import pytest

from backend.core import Store

ROOT = Path(__file__).resolve().parent.parent


def test_store_refuses_non_temp_path_and_creates_nothing():
    probe = Path.cwd() / "guard-probe.db"
    with pytest.raises(RuntimeError, match="temp"):
        Store(str(probe))
    assert not probe.exists()


def test_store_allows_temp_path(tmp_path):
    Store(str(tmp_path / "ok.db"))
    assert (tmp_path / "ok.db").exists()


def test_e2e_server_refuses_non_temp_db_before_app_import():
    db = ROOT / "guard-probe.db"
    run = subprocess.run([sys.executable, "-I", str(ROOT / "scripts" / "e2e_server.py"), "--port", "18999", "--db", str(db)],
                         capture_output=True, text=True, timeout=60)
    assert run.returncode != 0
    assert "temp" in run.stderr
    assert not db.exists()
