from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.shortlist_routes import shortlist_router
from backend.shortlist_types import Candidate


def client(snapshot):
    pipe = SimpleNamespace(resident=SimpleNamespace(current=lambda: snapshot))
    app = FastAPI()
    app.include_router(shortlist_router(pipe, lambda: None, None, None))
    return TestClient(app)


def test_resident_unavailable_before_first_generation():
    body = client(None).get("/api/shortlist/resident").json()
    assert body["available"] is False and body["horizons"] == {}


def test_resident_serves_ranked_snapshot_without_store():
    rows = tuple(Candidate("swing", f"NSE_EQ|K{i}", f"S{i}", None, 90 - i, {}, None) for i in range(5))
    snap = SimpleNamespace(generation=3, built_at=1.0, listings=8872, horizons={"swing": rows}, scored={"swing": 5})
    body = client(snap).get("/api/shortlist/resident?horizon=swing&limit=2").json()
    assert body["generation"] == 3 and body["listings"] == 8872
    assert [r["symbol"] for r in body["horizons"]["swing"]["rows"]] == ["S0", "S1"]
