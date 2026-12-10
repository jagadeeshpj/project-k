from datetime import datetime, timedelta
from decimal import Decimal

from fastapi.testclient import TestClient

from backend import app as server
from backend.core import Store
from backend.lifecycle import IST
from backend.setup_score import SetupRequest, opening_range, score_setup


NOW = datetime(2026, 12, 4, 10, 30, tzinfo=IST)


def test_seven_conditions_can_reach_exact_threshold_without_optional_coverage():
    history = [{"time": int((NOW - timedelta(days=offset)).timestamp()), "close": 220 - offset, "volume": 100}
               for offset in range(175, 0, -1) if (NOW - timedelta(days=offset)).weekday() < 5]
    setup = SetupRequest(symbol="INFY", exchange="NSE", entry_price=22000)
    result = score_setup(setup, NOW, history, history, history[-25:], 150, None, None)
    assert result["score"] == 6 and result["max_score"] == 9 and result["tradeable"] is True
    assert len(result["conditions"]) == 7 and not result["insufficient_data"]
    relative = next(item for item in result["conditions"] if item["name"] == "Relative volume")
    assert relative["points_awarded"] == 1 and relative["detail"].startswith(str(Decimal("1.50")))
    assert any("Sector" in warning for warning in result["data_warnings"])


def test_opening_range_requires_contiguous_completed_bars():
    at = NOW.replace(hour=9, minute=15)
    rows = [{"time": int(at.timestamp()) + 300 * i, "high": 110, "low": 100, "close": 106} for i in range(3)]
    rows.extend([{"time": int(at.timestamp()) + 900, "high": 120, "low": 104, "close": 116},
                 {"time": int(at.timestamp()) + 1200, "high": 120, "low": 101, "close": 101}])
    at = at.replace(minute=35)
    result = opening_range(rows, at, 11100)
    assert result["state"] == "ABOVE_RANGE" and result["trigger_at"] == rows[3]["time"]
    assert result["high_paise"] == 11000
    assert opening_range([rows[0], *rows[2:]], at, 11100)["state"] == "UNAVAILABLE"
    assert opening_range(rows, at.replace(minute=40), 11100)["state"] == "BACK_INSIDE_RANGE"


def test_setup_api_leaves_missing_scores_unknown_and_blocks_short(tmp_path, monkeypatch):
    store = Store(tmp_path / "setup.db")
    monkeypatch.setattr(server, "store", store)
    monkeypatch.setattr(server.market, "candles", lambda *args, **kwargs: [])
    client = TestClient(server.app, base_url="http://127.0.0.1")
    body = {"symbol": "BSE:INFY", "exchange": "BSE", "entry_price": 150000, "side": "BUY"}
    response = client.post("/api/scanner/setup-score?include_opening_range=true", json=body)
    assert response.status_code == 200
    result = response.json()
    assert result["symbol"] == "INFY" and result["exchange"] == "BSE"
    assert result["verdict"] == "INSUFFICIENT_DATA" and result["score"] is None
    assert result["opening_range"]["state"] == "UNAVAILABLE"
    assert client.post("/api/scanner/setup-score", json={**body, "exchange": "NSE"}).status_code == 422
    assert client.post("/api/scanner/setup-score", json={**body, "side": "SELL"}).status_code == 409
    assert not store.orders()
