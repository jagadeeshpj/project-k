import json

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.core import Store
from backend.decision_routes import decision_router
from backend.intelligence import set_hold
from tests.gate_helpers import seed_pass


def make(tmp_path):
    store = Store(str(tmp_path / "d.db"))
    app = FastAPI()
    app.include_router(decision_router(lambda: store))
    return store, TestClient(app, base_url="http://127.0.0.1")


def test_list_gate_and_holds(tmp_path):
    store, client = make(tmp_path)
    assert client.get("/api/decision-centre/gate/INFY").json()["latest"] is None
    with store.connect() as conn:
        conn.execute("INSERT INTO decisions(symbol,score,action,reports,created_at) VALUES ('INFY',55,'HOLD',?,'2026-01-01T00:00:00Z')",
                     (json.dumps([{"agent": "Momentum", "verdict": "BUY", "rationale": "ok"}]),))
    rows = client.get("/api/decision-centre/list").json()
    assert rows[0]["symbol"] == "INFY" and rows[0]["reports"][0]["agent"]
    seed_pass(store, "INFY", verdict="HOLD", reasons=["stale"])
    body = client.get("/api/decision-centre/gate/infy").json()
    assert body["latest"]["verdict"] == "HOLD" and body["latest"]["flags"] == []
    assert [b["symbol"] for b in client.get("/api/decision-centre/holds").json()["gate_blocks"]] == ["INFY"]
    set_hold(store, "INFY", "Unverified leak")
    held = client.get("/api/decision-centre/gate/INFY").json()
    assert held["blocked"] and held["latest"] is None and held["holds"]
    assert client.get("/api/decision-centre/holds").json()["gate_blocks"] == []


def test_origin_forbidden(tmp_path):
    _, client = make(tmp_path)
    assert client.get("/api/decision-centre/list", headers={"origin": "http://evil.example"}).status_code == 403


def test_list_skips_non_dict_report_items(tmp_path):
    store, client = make(tmp_path)
    with store.connect() as conn:
        conn.execute("INSERT INTO decisions(symbol,score,action,reports,created_at) VALUES ('INFY',55,'HOLD',?,'2026-01-01T00:00:00Z')",
                     (json.dumps([None, "x", 3, {"agent": "Momentum", "verdict": "BUY", "rationale": "ok"}]),))
    response = client.get("/api/decision-centre/list")
    assert response.status_code == 200 and len(response.json()[0]["reports"]) == 1


def test_list_passes_through_audit_fields(tmp_path):
    store, client = make(tmp_path)
    with store.connect() as conn:
        conn.execute("INSERT INTO decisions(symbol,score,action,reports,created_at) VALUES ('TCS',72,'HOLD',?,'2026-01-01T00:00:00Z')",
                     (json.dumps([{
                         "agent": "Critical Review",
                         "verdict": "HOLD",
                         "rationale": "Checked risks",
                         "source": "groq",
                         "model": "openai/gpt-oss-120b",
                         "objections": ["Missing YoY"],
                         "objections_checked": ["reviewed completeness"],
                         "unresolved_risks": ["valuation risk"],
                     }]),))
    report = client.get("/api/decision-centre/list").json()[0]["reports"][0]
    assert report["source"] == "groq"
    assert report["model"] == "openai/gpt-oss-120b"
    assert report["objections"] == ["Missing YoY"]
    assert report["objections_checked"] == ["reviewed completeness"]
    assert report["unresolved_risks"] == ["valuation risk"]
