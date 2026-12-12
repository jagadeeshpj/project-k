from fastapi.testclient import TestClient

from backend import app as server
from backend.core import Store, execute
from tests.gate_helpers import seed_pass


def test_guardian_positions_join_open_position(tmp_path, monkeypatch):
    store = Store(tmp_path / "g.db")
    monkeypatch.setattr(server, "store", store)
    seed_pass(store, "INFY")
    execute(store, "INFY", "BUY", 1, 1850.0)
    data = TestClient(server.app, base_url="http://localhost").get("/api/guardian/positions").json()
    row = data["positions"][0]
    assert (row["symbol"], row["quantity"], row["stop"], row["sector"]) == ("INFY", 1, None, None)
    assert row["opened_at"] and data["emergency_stop"] is False
