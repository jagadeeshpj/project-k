"""Audit E1 UI-backend contract checks and recovery settings audit logging."""
from pathlib import Path
import re

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.core import Store, verify_audit_chain
from backend.intelligence import CATEGORIES
from backend.intelligence_routes import PublicReference
from backend.lifecycle import SessionSettings
from backend.order_blocks import detect_order_blocks
from backend.order_flow_engine import build_volume_profile
from backend.order_flow_service import OrderFlowService
from backend.portfolio_tools import performance
from backend.session_routes import SessionService, session_router
from backend.strategy_book import StrategyBook, load as load_strategy_book, strategy_router
from backend.upstox_routes import localhost_settings

WS_DIR = Path(__file__).resolve().parents[1] / "backend" / "static" / "ws"


def _read_ws(name: str) -> str:
    return (WS_DIR / name).read_text(encoding="utf-8")


class _StubMarket:
    connection = "DISCONNECTED"
    enabled = False

    def quote_snapshot(self, _symbols=None):
        return {}, "UNAVAILABLE"


def _make_session_app(store: Store) -> FastAPI:
    app = FastAPI()
    svc = SessionService(_StubMarket(), None, None)
    app.include_router(session_router(svc, lambda: store, lambda: True))
    app.include_router(strategy_router(lambda: store, localhost_settings))
    return app


def test_ai_research_volume_profile_and_order_block_contracts(tmp_path):
    bars = [
        {"time": 1_700_000_000 + i * 300, "open": 100.0, "high": 102.0, "low": 99.0, "close": 101.0, "volume": 1000}
        for i in range(20)
    ]
    profile = build_volume_profile(bars)
    assert profile["bins"], "expected non-empty profile bins"
    sample_bin = profile["bins"][0]
    for key in ("volume", "buy_volume", "sell_volume", "unknown_volume"):
        assert key in sample_bin

    # Verify volume_profile_for contract keys
    store = Store(str(tmp_path / "vp.db"))
    of_svc = OrderFlowService(lambda: store, _StubMarket(), lambda: True)
    vp_payload = of_svc.volume_profile_for("INFY", interval="5m")
    assert "bar_source" in vp_payload
    assert "source" in vp_payload["profile"]

    js = _read_ws("ai-research.js")
    assert "vp.bar_source" in js
    assert "vp.profile?.source" in js
    assert "b.volume ?? b.total" in js
    assert "b.buy_volume ?? b.buy" in js
    assert "b.sell_volume ?? b.sell" in js
    assert "b.unknown_volume ?? b.unknown" in js
    assert "b.invalidation_level ?? b.invalidation" in js

    # Confirm detect_order_blocks exposes invalidation_level (never raw invalidation)
    ob_bars = [
        {"time": 1_700_000_000 + i * 300, "open": 100.0, "high": 101.0, "low": 99.5, "close": 100.0, "volume": 500}
        for i in range(10)
    ]
    ob_bars.append({"time": 1_700_000_000 + 10 * 300, "open": 100.5, "high": 101.0, "low": 99.8, "close": 99.9, "volume": 800})
    ob_bars.append({"time": 1_700_000_000 + 11 * 300, "open": 100.0, "high": 108.0, "low": 100.0, "close": 107.0, "volume": 5000})
    ob = detect_order_blocks(ob_bars, interval_seconds=300, now=1_700_000_000 + 20 * 300, current_price=101.0)
    blocks = ob["active"] + ob["excluded"]
    assert blocks, "expected at least one detected order block"
    assert "invalidation_level" in blocks[0]


def test_discover_order_block_invalidation_contract():
    js = _read_ws("discover.js")
    assert "b.invalidation_level ?? b.invalidation" in js
    assert re.search(r"if\s*\(\s*b\.invalidation\s*!=", js) is None


def test_portfolio_average_win_loss_contract():
    perf = performance([
        {"net_pnl_paise": 500, "gross_pnl_paise": 520, "total_charges_paise": 20},
        {"net_pnl_paise": -200, "gross_pnl_paise": -180, "total_charges_paise": 20},
    ])
    assert perf["average_win_paise"] == 500
    assert perf["average_loss_paise"] == -200

    js = _read_ws("portfolio.js")
    assert "s?.average_win_paise" in js
    assert "s?.average_loss_paise" in js
    assert "avg_win_paise" not in js
    assert "avg_loss_paise" not in js


def test_activity_public_reference_contract():
    required_fields = {name for name, info in PublicReference.model_fields.items() if info.is_required()}
    assert {"category", "title", "url", "public_authorized"}.issubset(required_fields)

    js = _read_ws("activity.js")
    assert "category: category.value" in js
    assert "public_authorized: publicAuthorized.checked" in js
    assert 'id: "att-public-authorized", type: "checkbox"' in js
    # Ensure checkbox is not pre-checked
    assert 'id: "att-public-authorized", type: "checkbox", checked' not in js

    # All listed categories in activity.js must be valid backend CATEGORIES
    listed = re.findall(r'\["([a-z_]+)",\s*"[^"]+"\]', js.split("function attestationForm()", 1)[0].split("const REF_CATEGORIES", 1)[1])
    assert "announcement" in listed
    assert set(listed).issubset(set(CATEGORIES))


def test_home_strategies_session_defaults_spend_and_news_approvability(tmp_path):
    store = Store(str(tmp_path / "home.db"))
    app = _make_session_app(store)
    client = TestClient(app, base_url="http://127.0.0.1:8001")

    with store.connect() as conn:
        book = load_strategy_book(conn)
    assert isinstance(book, StrategyBook)

    strat_res = client.get("/api/strategies")
    assert strat_res.status_code == 200
    assert isinstance(strat_res.json()["strategies"], dict)

    sess_res = client.get("/api/sessions")
    assert sess_res.status_code == 200
    defaults = sess_res.json()["defaults"]
    expected = SessionSettings().model_dump(mode="json")
    assert defaults == expected
    assert SessionSettings.model_fields["ai_calls"].metadata

    js = _read_ws("home.js")
    assert "Array.isArray(raw) ? raw : Object.entries(raw || {}).map(([horizon, s]) => ({ horizon, ...s }))" in js
    assert "max: 2000" in js
    assert "max: 500, required: true, value: 60" not in js
    assert "value: 5" not in js
    assert "value: 10000" not in js
    assert "value: 500" not in js
    assert "value: 100" not in js
    assert "value: 60" not in js
    assert "AI spend: $0.00" not in js
    assert "r.ai_spend_usd ?? m.ai_spend_usd" in js
    assert "r.news_approvability ?? m.news_approvability" in js
    assert "home-news-approvability" in js


def test_order_flow_has_no_legacy_guardian_redirect():
    js = _read_ws("order-flow.js")
    assert 'location.hash = "#guardian"' not in js
    assert "nexus:open-paper-ticket" in js


def test_recovery_settings_update_writes_audit_log(tmp_path):
    store = Store(str(tmp_path / "rec.db"))
    app = _make_session_app(store)
    client = TestClient(app, base_url="http://127.0.0.1:8001")

    res = client.put("/api/recovery/settings", json={"backup_hours": 12, "retain_backups": 10, "min_free_mb": 256})
    assert res.status_code == 200
    assert res.json() == {"backup_hours": 12, "retain_backups": 10, "min_free_mb": 256}

    with store.connect() as conn:
        rows = conn.execute("SELECT event, detail FROM audit_log ORDER BY id").fetchall()
        chain = verify_audit_chain(conn, store.checkpoint_dir)
    assert len(rows) == 1
    assert rows[0]["event"] == "recovery_settings_updated"
    assert '"backup_hours": 12' in rows[0]["detail"]
    assert '"retain_backups": 10' in rows[0]["detail"]
    assert '"min_free_mb": 256' in rows[0]["detail"]
    assert chain == {"ok": True, "problems": []}
