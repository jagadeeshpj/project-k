from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.core import Store
from backend.tracking_routes import tracking_router


def client(tmp_path):
    store = Store(tmp_path / "t.db")
    store.init()
    app = FastAPI()
    app.include_router(tracking_router(lambda: store))
    return TestClient(app, base_url="http://localhost")


def test_track_list_untrack(tmp_path):
    c = client(tmp_path)
    assert c.get("/api/tracking").json() == {"items": []}
    r = c.post("/api/tracking", json={"symbol": "tcs", "reason": "breakout watch"})
    assert r.status_code == 201 and r.json()["symbol"] == "TCS" and r.json()["status"] == "TRACKING"
    c.post("/api/tracking", json={"symbol": "TCS", "reason": "updated"})  # upsert, no duplicate
    items = c.get("/api/tracking").json()["items"]
    assert [(i["symbol"], i["reason"]) for i in items] == [("TCS", "updated")]
    assert c.delete("/api/tracking/tcs").status_code == 200
    assert c.delete("/api/tracking/TCS").status_code == 404
    assert c.get("/api/tracking").json()["items"] == []


def test_validation(tmp_path):
    c = client(tmp_path)
    assert c.post("/api/tracking", json={"symbol": "TCS", "reason": "  "}).status_code == 422
    assert c.post("/api/tracking", json={"symbol": "TCS"}).status_code == 422
    assert c.post("/api/tracking", json={"symbol": "bad symbol!", "reason": "x"}).status_code == 422
    assert c.get("/api/tracking").json()["items"] == []


def test_non_local_host_refused(tmp_path):
    c = client(tmp_path)
    assert TestClient(c.app, base_url="http://evil.example").get("/api/tracking").status_code == 403


def test_get_does_not_create_table_and_tolerates_missing(tmp_path):
    store = Store(tmp_path / "t.db")
    store.init()
    app = FastAPI()
    app.include_router(tracking_router(lambda: store))
    c = TestClient(app, base_url="http://localhost")
    with store.connect() as conn:
        conn.execute("DROP TABLE IF EXISTS tracked_instruments")
    assert c.get("/api/tracking").json() == {"items": []}
    assert c.delete("/api/tracking/TCS").status_code == 404
    with store.connect() as conn:
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='tracked_instruments'").fetchone() is None
    assert c.post("/api/tracking", json={"symbol": "TCS", "reason": "x"}).status_code == 201
