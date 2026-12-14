"""MR-32 evidence-failure pause: the UI can read the pause and the user can resume it (localhost only, audited)."""
from importlib import import_module

import pytest
from fastapi.testclient import TestClient

from backend.core import Store

server = import_module("backend.app")


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("NEXUS_MARKET_MODE", "fixture")
    instance = Store(str(tmp_path / "paper.db"))
    monkeypatch.setattr(server, "store", instance)
    return instance


@pytest.fixture
def client(store):
    with TestClient(server.app, base_url="http://127.0.0.1") as client:
        yield client


def test_pause_is_visible_and_resume_clears_it(client, store):
    assert client.get("/api/engine/evidence-pause").json() == {"paused": False, "since": None, "reason": None}
    store.set_setting("evidence_pause", "1765700000")
    paused = client.get("/api/engine/evidence-pause").json()
    assert paused["paused"] is True and paused["since"] == 1765700000 and "Evidence" in paused["reason"]
    resumed = client.post("/api/engine/evidence-resume")
    assert resumed.status_code == 200 and resumed.json()["paused"] is False
    with store.connect() as conn:
        assert conn.execute("SELECT 1 FROM settings WHERE key='evidence_pause'").fetchone() is None
    requested = [row for row in store.activity() if row["event"] == "evidence_resume_requested"]
    assert requested and requested[0]["actor"] == "user" and requested[0]["detail"] == {"was_paused": True}
    assert "evidence_layer_resumed" in [row["event"] for row in store.activity()]


def test_resume_refuses_cross_site(client, store):
    store.set_setting("evidence_pause", "1765700000")
    response = client.post("/api/engine/evidence-resume", headers={"origin": "http://evil.example"})
    assert response.status_code == 403
    assert client.get("/api/engine/evidence-pause").json()["paused"] is True
