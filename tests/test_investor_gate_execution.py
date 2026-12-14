import asyncio
from time import time
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend import app as server
from backend.core import Store, execute
from backend import engine as engine_module
from backend.engine import Engine, EngineConfig, Review, save_engine
from backend.investor_gate import latest_verdict, record_verdict
from backend.lifecycle import SessionSettings, authorize
from backend.ai_providers import Providers
from backend.upstox import UpstoxMarket
from tests.gate_helpers import seed_pass
from tests.test_rotation import STAMP, approval, desk  # noqa: F401  (fixtures)
from tests.test_upstox_engine import EQUITY_KEY, packet

ISIN = "INE009A01021"


@pytest.fixture
def store(tmp_path):
    return Store(str(tmp_path / "gate.db"))


def session_for(store):
    return authorize(store, SessionSettings(mode="paper"), int(time()) + 3600)


def auto_buy(store, session, request_id, symbol="INFY"):
    return execute(store, symbol, "BUY", 1, 100, request_id, issuer="INE000TEST01", managed=(98, 104), session_id=session)


def test_paper_buy_blocked_by_forced_hold(store):
    seed_pass(store, "INFY", verdict="HOLD", reasons=["Critical flag X unresolved"])
    with pytest.raises(ValueError, match="^Investor gate:.*Critical flag X unresolved"):
        execute(store, "INFY", "BUY", 1, 100, "manual-hold")
    with store.connect() as conn:
        assert conn.execute("SELECT 1 FROM paper_order_rejections WHERE intent_id='manual-hold'").fetchone()
        assert conn.execute("SELECT 1 FROM audit_log WHERE event='investor_gate_order_blocked'").fetchone()
    assert store.orders() == []


def test_autonomous_buy_requires_fresh_pass(store):
    session = session_for(store)
    with pytest.raises(ValueError, match="Investor gate"):
        auto_buy(store, session, "a-none")
    seed_pass(store, "INFY", "a-expired", age=301)
    with pytest.raises(ValueError, match="expired"):
        auto_buy(store, session, "a-expired")
    seed_pass(store, "INFY", "someone-else")
    with pytest.raises(ValueError, match="different candidate"):
        auto_buy(store, session, "a-mine")
    assert store.orders() == []
    seed_pass(store, "INFY", "a-ok")
    assert auto_buy(store, session, "a-ok")["status"] == "FILLED"


PASS_ANALYSIS = {"earnings": {"data_state": "FRESH", "age_days": 40, "reporting_period_end": "2026-09-30"}, "red_flags": []}


def run_engine_candidate(tmp_path, monkeypatch, analysis, record=None):
    database = Store(str(tmp_path / "engine.db"))
    from backend.strategy_book import authorize as authorize_strategy
    authorize_strategy(database, "intraday")  # decision 1: autonomous entries need the strategy authorized
    config = EngineConfig(running=True, entries_paused=False, mode="paper")
    save_engine(database, config)
    feed = UpstoxMarket()
    feed.connection = "CONNECTED"
    feed.accept_frame(packet(price=100), {EQUITY_KEY: "INFY"})
    engine = Engine(feed, Providers())

    async def evidence(*_):
        return {"symbol": "INFY", "issuer": "INE009A01021", "evidence": {
            "market": {"bars": [{"volume": 1_000, "close": p} for p in [90, 95, 99]]}, "fundamental": {}, "news": {}},
            "investor_analysis": analysis}

    async def review(_store, role, *_):
        key = {"News": "news", "Fundamental Research": "fundamental"}.get(role, "market")
        return Review(decision="APPROVE", evidence=[key], rationale="Test", limitations="Test", objections=[]), 1, None

    monkeypatch.setattr(engine, "evidence", evidence)
    monkeypatch.setattr(engine, "review", review)
    if record:
        monkeypatch.setattr("backend.engine.gate_record", record)
    session = session_for(database)
    result = asyncio.run(engine.candidate(database, config, {"symbol": "INFY", "price": 100, "momentum_score": 90},
                                          str(uuid4()), session_id=session))
    return database, result


def forged_record(setup):
    original = engine_module.gate_record

    def record(store, conn, symbol, evidence, result, forced, reviews, **owner):
        if setup == "expired":  # real PASS, but stamped already past its 300s validity
            record_verdict(conn, symbol=symbol, issuer=evidence.get("issuer"), result=result, original_reviews=reviews,
                           forced=forced, threshold_days=result["threshold_days"], now=int(time()) - 301, **owner)
        elif setup == "other":
            original(store, conn, symbol, evidence, result, forced, reviews, candidate_id="another-candidate")
        else:
            original(store, conn, symbol, evidence, result, forced, reviews, **owner)
    return record


@pytest.mark.parametrize("setup", ["expired", "other"])
def test_engine_commit_path_rejects_stale_or_foreign_pass(tmp_path, monkeypatch, setup):
    database, _ = run_engine_candidate(tmp_path, monkeypatch, PASS_ANALYSIS, forged_record(setup))
    assert database.orders() == []
    with database.connect() as conn:
        assert conn.execute("SELECT 1 FROM audit_log WHERE event='risk_rejected' AND detail LIKE '%Investor gate%'").fetchone()


def test_engine_fresh_matching_pass_fills(tmp_path, monkeypatch):
    database, _ = run_engine_candidate(tmp_path, monkeypatch, PASS_ANALYSIS, forged_record("fresh"))
    assert [row["side"] for row in database.orders()] == ["BUY"]


def test_engine_non_pass_gate_stops_at_consensus(tmp_path, monkeypatch):
    database, result = run_engine_candidate(tmp_path, monkeypatch, {})
    assert result["action"] == "HOLD"
    assert database.orders() == []
    with database.connect() as conn:
        verdict = latest_verdict(conn, "INFY")
    assert verdict["verdict"] != "PASS"  # INVESTOR_GATE outcome code is covered in test_investor_gate_flow


def test_manual_buy_no_verdict_blocked(store):  # 2026-12-11 decision: fail closed, same as autonomous
    with pytest.raises(ValueError, match="No investor analysis on record"):
        execute(store, "INFY", "BUY", 1, 100, issuer=ISIN)
    assert store.orders() == []
    seed_pass(store, "INFY", issuer=ISIN)
    assert execute(store, "INFY", "BUY", 1, 100, issuer=ISIN)["status"] == "FILLED"


def test_manual_buy_old_failed_verdict_still_blocks(store):
    seed_pass(store, "INFY", verdict="HOLD", reasons=["stale"], age=3 * 86400)
    with pytest.raises(ValueError, match="Investor gate"):
        execute(store, "INFY", "BUY", 1, 100)


def test_failed_verdict_blocks_other_venue_same_issuer(store):
    seed_pass(store, "INFY", issuer=ISIN, verdict="HOLD", reasons=["stale"])
    with pytest.raises(ValueError, match="Investor gate"):
        execute(store, "BSE:INFY", "BUY", 1, 100, issuer=ISIN)
    seed_pass(store, "BSE:INFY", issuer="INE000000000")
    assert execute(store, "BSE:INFY", "BUY", 1, 100, issuer="INE000000000")["status"] == "FILLED"


def test_venue_pass_does_not_override_other_venue_hold(store):
    seed_pass(store, "INFY", issuer=ISIN, verdict="HOLD", reasons=["stale"], age=10)
    seed_pass(store, "BSE:INFY", issuer=ISIN)
    with pytest.raises(ValueError, match="Investor gate"):
        execute(store, "BSE:INFY", "BUY", 1, 100, issuer=ISIN)


def test_protective_sell_never_gated(store):
    session = session_for(store)
    seed_pass(store, "INFY", "p-1")
    auto_buy(store, session, "p-1")
    seed_pass(store, "INFY", verdict="HOLD", reasons=["bad"])
    store.set_setting("emergency_stop", "true")
    assert execute(store, "INFY", "SELL", 1, 97, protective=True)["status"] == "FILLED"


def test_manual_sell_never_gated(store):
    seed_pass(store, "INFY", age=10)
    execute(store, "INFY", "BUY", 2, 100)
    seed_pass(store, "INFY", verdict="HOLD", reasons=["bad"])
    assert execute(store, "INFY", "SELL", 1, 100)["status"] == "FILLED"


def test_core_execute_refuses_buy_without_pass(store):
    session = session_for(store)
    with pytest.raises(ValueError, match="Investor gate"):
        execute(store, "INFY", "BUY", 1, 100, issuer="INE000TEST01", managed=(98, 104), session_id=session)


def test_rotation_cancel_never_gated(desk, monkeypatch):  # noqa: F811
    store, request = desk
    from backend import rotation
    reservation = rotation.reserve(store, request)
    seed_pass(store, "TCS", verdict="HOLD", reasons=["bad"], now=STAMP)
    monkeypatch.setattr(server, "store", store)
    monkeypatch.setenv("NEXUS_MARKET_MODE", "fixture")  # live lifespan starts network workers whose threads outlive this test
    with TestClient(server.app, base_url="http://localhost") as client:
        response = client.post(f"/api/portfolio/rotations/{reservation['id']}/cancel", json={"version": reservation["version"]})
    assert response.status_code == 200 and response.json()["status"] == "CANCELLED"


def test_rotation_gate_fails_before_sell(approval):  # noqa: F811
    store, pending, candidate, row, _ = approval
    seed_pass(store, "TCS", candidate, verdict="HOLD", reasons=["bad"], now=STAMP)
    from backend import rotation
    with pytest.raises(ValueError, match="Investor gate"):
        rotation.run_rotation(store, None, pending, candidate, row, {}, 20_000)
    assert [o["side"] for o in store.orders()] == ["BUY"]


def test_rotation_issuer_hold_on_other_venue_rejects_before_sell(approval):  # noqa: F811
    store, pending, candidate, row, _ = approval
    from backend import rotation
    from tests.test_rotation import TARGET
    seed_pass(store, "BSE:TCS", issuer=TARGET.isin, verdict="HOLD", reasons=["other venue"], now=STAMP)
    with pytest.raises(ValueError, match="Investor gate"):
        rotation.run_rotation(store, None, pending, candidate, row, {}, 20_000)
    assert [o["side"] for o in store.orders()] == ["BUY"]
    with store.connect() as conn:
        assert conn.execute("SELECT quantity FROM positions WHERE symbol='INFY'").fetchone()[0] == 8


def test_autonomous_buy_blocked_by_other_venue_hold_same_issuer(store):
    session = session_for(store)
    seed_pass(store, "INFY", issuer=ISIN, verdict="HOLD", reasons=["stale"], age=10)
    seed_pass(store, "BSE:INFY", "a-x", issuer=ISIN)
    with pytest.raises(ValueError, match="Investor gate"):
        execute(store, "BSE:INFY", "BUY", 1, 100, "a-x", managed=(98, 104), session_id=session, issuer=ISIN)
    assert store.orders() == []


def test_autonomous_buy_fills_without_other_venue_verdict(store):
    session = session_for(store)
    seed_pass(store, "BSE:INFY", "a-y", issuer=ISIN)
    assert execute(store, "BSE:INFY", "BUY", 1, 100, "a-y", managed=(98, 104), session_id=session,
                   issuer=ISIN)["status"] == "FILLED"


def test_issuer_index_exists(store):
    with store.connect() as conn:
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_investor_gate_issuer'").fetchone()


def test_manual_route_passes_isin_to_gate(store, monkeypatch):
    from types import SimpleNamespace
    seed_pass(store, "INFY", issuer=ISIN, verdict="HOLD", reasons=["stale"])
    monkeypatch.delenv("NEXUS_MARKET_MODE", raising=False)
    monkeypatch.setattr(server, "store", store)
    tick = {"price": 100.0, "source": "LIVE", "segment": "BSE_EQ", "trade_time": None}
    stub = SimpleNamespace(quote_snapshot=lambda: ({"BSE:INFY": tick}, None),
                           fee_instrument=lambda symbol, t: SimpleNamespace(isin=ISIN))
    monkeypatch.setattr(server, "market", stub)
    real = server.execute

    def route_execute(*args, **kwargs):  # skip unrelated manual-auth/trade-plan guards; issuer must still arrive from the route
        assert kwargs["issuer"] == ISIN
        kwargs.update(require_manual_authorization=False, require_trade_plan=False, instrument=None)
        return real(*args, **kwargs)

    monkeypatch.setattr(server, "execute", route_execute)
    client = TestClient(server.app, base_url="http://localhost")  # no `with`: skip the lifespan workers
    response = client.post("/api/orders", json={"symbol": "BSE:INFY", "side": "BUY", "quantity": 1, "request_id": str(uuid4())})
    assert response.status_code == 422 and "Investor gate" in response.text
