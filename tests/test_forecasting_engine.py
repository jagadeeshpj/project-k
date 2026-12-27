from datetime import date, datetime, timedelta, timezone

import math
import random
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.core import Store
from backend.forecast_routes import forecast_router
from backend.forecasting import engine
from backend.lifecycle import IST


def series(n, mu=0.0004, sigma=0.01, seed=7, start=100.0):
    g = random.Random(seed)
    acc, closes = 0.0, [start]
    for _ in range(n):
        acc += g.gauss(mu, sigma)
        closes.append(start * math.exp(acc))
    d0 = date(2022, 1, 3)
    days = [d0 + timedelta(days=i) for i in range(n + 1)]
    return closes, days


def test_log_returns_known_values():
    r = engine.log_returns([100, 110, 99])
    assert r == pytest.approx([math.log(1.1), math.log(0.9)])
    with pytest.raises(ValueError):
        engine.log_returns([100, 0, 5])


def test_constant_growth_has_zero_width_drift_and_exact_median():
    closes = [100 * 1.001 ** i for i in range(300)]
    r = engine.log_returns(closes)
    res = engine.interval_methods(r, closes[-1], 21, random.Random(1), 200)
    assert res["naive"][1] == closes[-1]
    assert res["drift"][1] == pytest.approx(closes[-1] * 1.001 ** 21)
    lo, mid, hi = res["bootstrap"]
    assert lo == pytest.approx(mid) == pytest.approx(hi)  # every resample identical


def test_ewma_sigma_matches_constant_vol():
    g = random.Random(3)
    r = [g.gauss(0, 0.02) for _ in range(4000)]
    assert engine.ewma_sigma(r) == pytest.approx(0.02, rel=0.35)


def test_ordering_and_fields():
    closes, days = series(400)
    out = engine.forecast("TEST", closes, days, "3M")
    assert out["status"] == "ok" and "not a forecast" in out["label"]
    s = out["scenarios"]
    assert s["bear"]["price"] < s["base"]["price"] < s["bull"]["price"]
    for m in out["methods"].values():
        assert m["p10"] < m["p50"] < m["p90"] and m["n_observations"] == 400 and m["horizon"] == "3M" and m["data_window"]
    assert all(p["p10"] <= p["p50"] <= p["p90"] for p in out["fan"])
    assert out["volatility_cone"][0]["min"] <= out["volatility_cone"][0]["current"] <= out["volatility_cone"][0]["max"]


def test_short_history_refused():
    closes, days = series(100)
    out = engine.forecast("TEST", closes, days, "1M")
    assert out["status"] == "refused" and "252" in out["reason"] and out["n_observations"] == 100
    assert "fan" not in out


def test_deterministic():
    closes, days = series(400)
    assert engine.forecast("TEST", closes, days, "1M") == engine.forecast("TEST", closes, days, "1M")


def test_walk_forward_real_scores_and_insufficient():
    closes, days = series(700)
    wf = engine.forecast("TEST", closes, days, "1M")["walk_forward"]
    assert wf["status"] == "ok" and wf["n_origins"] >= 10
    assert wf["methods"]["naive"]["mae_vs_naive"] == 1.0
    assert all(0 <= m["interval_coverage_pct"] <= 100 for m in wf["methods"].values())
    # iid normal data: the 80% bands should be roughly calibrated
    assert 60 <= wf["methods"]["ewma"]["interval_coverage_pct"] <= 95
    short = engine.forecast("TEST", *series(300), "1Y")["walk_forward"]
    assert short["status"] == "insufficient" and short["methods"] == {}


class Market:
    def __init__(self, bars):
        self.bars = bars

    def candles(self, *a, **k):
        return self.bars


def client(tmp_path, bars, fixture=False):
    app = FastAPI()
    app.include_router(forecast_router(lambda: Store(tmp_path / "f.db"), Market(bars), lambda: fixture))
    return TestClient(app, base_url="http://localhost")


def bars_for(n):
    closes, _ = series(n)
    t0 = datetime(2022, 1, 3, 9, 15, tzinfo=IST)
    return [{"time": int((t0 + timedelta(days=i)).timestamp()), "close": c, "open": c, "high": c, "low": c, "volume": 1} for i, c in enumerate(closes)]


def test_route_ok_refused_fixture_and_validation(tmp_path):
    five = client(tmp_path, bars_for(400)).get("/api/forecast/infy?horizon=5D").json()
    assert five["status"] == "ok" and five["horizon"] == "5D" and five["horizon_days"] == 5
    assert "not a forecast" in five["label"]
    ok = client(tmp_path, bars_for(400)).get("/api/forecast/infy?horizon=6M").json()
    assert ok["status"] == "ok" and ok["symbol"] == "INFY" and ok["horizon_days"] == 126
    assert client(tmp_path, bars_for(50)).get("/api/forecast/INFY").json()["status"] == "refused"
    assert client(tmp_path, [], fixture=True).get("/api/forecast/INFY").json()["status"] == "unavailable"
    assert client(tmp_path, []).get("/api/forecast/INFY?horizon=2Y").status_code == 422
    assert client(tmp_path, []).get("/api/forecast/bad%20sym").status_code == 422


def test_route_invalid_close_is_unavailable_and_disconnected_not_forced(tmp_path):
    bad = bars_for(400)
    bad[10]["close"] = -1
    body = client(tmp_path, bad).get("/api/forecast/INFY")
    assert body.status_code == 200 and body.json()["status"] == "unavailable"

    seen = []

    class Spy(Market):
        def candles(self, settings, *a, **k):
            seen.append(settings.enabled)
            return self.bars

    app = FastAPI()
    app.include_router(forecast_router(lambda: Store(tmp_path / "f.db"), Spy(bars_for(400))))
    TestClient(app, base_url="http://localhost").get("/api/forecast/INFY")
    assert seen == [False]  # settings are passed through, not forced enabled
