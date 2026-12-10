from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from backend import upstox
from backend.core import Store
from backend.investment import IPOSettings, ScenarioInputs, earnings_scenario, financial_series, investment_router, refresh_ipo_catalog


def test_financials_respect_matching_periods_and_unavailable_values():
    def history(category, *entries):
        return {"category": category, "history": [{"period": period, "value": value} for period, value in entries]}

    statements = {"income-statement": {"income_statement": [
        history("revenue", ("Mar 2026", 120), ("Mar 2025", 100), ("Mar 2023", 70)),
        history("net_profit", ("Mar 2026", 12), ("Mar 2025", -5)),
        history("operating_profit", ("Mar 2026", 24))]},
        "cash-flow": {"cash_flow": [history("operating", ("Mar 2026", 8), ("Mar 2023", 5))]}}
    annual = financial_series(statements, "yearly")
    assert annual[0]["revenue_yoy_pct"] == 20
    assert annual[0]["operating_margin_pct"] == 20
    assert annual[0]["profit_to_cash_conversion_pct"] == 66.67
    assert annual[0]["earnings_yoy_pct"] is None
    assert annual[0]["publication_at"] is None
    assert annual[1]["revenue_yoy_pct"] is None
    assert annual[1]["operating_cash_flow_cr"] is None
    assert financial_series(statements, "quarterly")[0]["operating_cash_flow_cr"] is None


def test_valuation_requires_assumptions_and_keeps_price_return_separate():
    result = earnings_scenario(ScenarioInputs(months=36, entry_pe=20, exit_pe=20, annual_eps_growth_pct=10))
    assert result["price_return_pct"] == 33.1
    assert result["annualized_price_return_pct"] == 10
    assert result["required_annual_eps_growth_pct"]["2"] == 25.99
    compressed = earnings_scenario(ScenarioInputs(months=36, entry_pe=20, exit_pe=10, annual_eps_growth_pct=10))
    assert compressed["price_return_pct"] < 0
    assert compressed["required_annual_eps_growth_pct"]["2"] > result["required_annual_eps_growth_pct"]["2"]


def test_ipo_is_read_only_and_reuses_timestamped_snapshot(tmp_path):
    store = Store(tmp_path / "ipo.db")
    calls = []

    class Market:
        def get(self, settings, path, params=None):
            assert settings.enabled
            calls.append((path, params))
            if path == "/v2/ipos":
                return [{"id": "verified-ipo", "name": "Verified IPO", "issue_type": "sme", "status": "upcoming"}]
            return {"id": "verified-ipo", "name": "Verified IPO", "maximum_price": 50, "minimum_quantity": 20,
                    "rhp_url": "https://example.org/filing.pdf", "drhp_url": "file:///opt/private.pdf", "gmp": 75}

    app = FastAPI()
    app.include_router(investment_router(Market(), lambda: Store(store.path)))
    client = TestClient(app, base_url="http://localhost")
    first = client.get("/api/investment/ipos?status=upcoming&issue_type=sme")
    assert first.status_code == 200
    assert first.json()["rows"][0]["company_name"] == "Verified IPO"
    assert first.json() == client.get("/api/investment/ipos?status=upcoming&issue_type=sme").json()
    assert len(calls) == 1
    details = client.get("/api/investment/ipos/verified-ipo").json()["record"]
    assert details["minimum_bid_at_cap"] == 1000
    assert details["prospectuses"] == {"rhp_url": "https://example.org/filing.pdf"}
    assert "gmp" not in details
    assert client.post("/api/investment/ipos/verified-ipo").status_code == 405
    assert store.orders() == []


def test_automatic_ipo_discovery_persists_stage_counts_and_deduplicates_alerts(tmp_path):
    store = Store(tmp_path / "ipo.db")
    slate = {"upcoming": ["announced-ipo"], "open": [], "closed": [], "listed": []}

    class Market:
        def get(self, settings, path, params):
            assert path == "/v2/ipos"
            status = params["status"]
            return [{"id": slug, "name": "Test IPO", "status": status} for slug in slate[status]]

    market = Market()
    config = upstox.MarketSettings(enabled=True)
    assert refresh_ipo_catalog(store, market, config, IPOSettings())["unique_observations"] == 1
    assert refresh_ipo_catalog(store, market, config, IPOSettings())["unique_observations"] == 1
    slate["upcoming"], slate["open"] = [], ["announced-ipo"]
    with store.connect() as conn:
        conn.execute("UPDATE research_cache SET expires=0")
    result = refresh_ipo_catalog(Store(store.path), market, config, IPOSettings())
    assert result["stages"]["open"] == {"observations": 1, "pages": 1, "complete": True}
    refresh_ipo_catalog(store, market, config, IPOSettings())
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM workstation_events WHERE type='IPO_DISCOVERED'").fetchone()[0] == 1
    assert store.orders() == []


@pytest.mark.parametrize("age,count", [(0.5, 40), (5, 400), (70, 1600)])
def test_market_data_read_budget_reserves_capacity_at_each_window(monkeypatch, age, count):
    market = upstox.UpstoxMarket()
    monkeypatch.setattr(upstox, "monotonic", lambda: 2000)
    market.read_requests.extend([2000 - age] * count)
    with pytest.raises(upstox.MarketError) as caught:
        market.reserve_read()
    assert caught.value.status == 429
    assert caught.value.retry_after >= 1
    market.reserve_read(priority=True)
    assert len(market.read_requests) == count + 1
