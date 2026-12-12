"""User decision 1: per-horizon autonomous paper strategies. Authorization, capital, risk and holding period are
per strategy; the 5 approvals, investor gates and independent execution checks stay mandatory for every horizon."""
import asyncio
from time import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend import app as server
from backend import shortlist_brain as b
from backend import strategy_book as sb
from backend.ai_providers import Providers
from backend.core import Store, execute
from backend.engine import Engine, EngineConfig, Review, save_engine
from backend.lifecycle import SessionSettings, authorize
from backend.shortlist_types import HORIZONS
from backend.upstox import UpstoxMarket
from tests.gate_helpers import seed_pass
from tests.test_upstox_engine import EQUITY_KEY, packet

NOW = 1_000_000
OK = {"status": "COMPLETE", "approvals": 5, "objections": 0, "finding_id": "f1", "fingerprint": "fp"}
PASS = {"id": 1, "symbol": "NSE:X", "verdict": "PASS", "expires_at": NOW + 100}


def dos(horizon):
    return SimpleNamespace(symbol="X", horizon=horizon, passes=True, status="PASSED", blockers=[], fingerprint="fp")


def gates(**kw):
    base = dict(verdicts=[PASS], session={"state": "ACTIVE"}, entry_cutoff=NOW + 500, paper_mode=True, news_checked=True,
                authorized=frozenset(HORIZONS))
    return b.GateReads(**{**base, **kw})


# --- Stage 5 brain -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("horizon", HORIZONS)
def test_every_horizon_eligible_only_when_its_strategy_is_authorized(horizon):
    assert b.consolidate(dos(horizon), OK, gates(), freshness="FRESH", now=NOW).status == "ENGINE_ELIGIBLE"
    others = frozenset(HORIZONS) - {horizon}
    assert b.consolidate(dos(horizon), OK, gates(authorized=others), freshness="FRESH", now=NOW).status == "ALERT"


@pytest.mark.parametrize("horizon", HORIZONS)
@pytest.mark.parametrize("research,g,want", [
    ({**OK, "approvals": 4}, {}, "MONITOR"),
    ({**OK, "objections": 1}, {}, "MONITOR"),
    (OK, {"verdicts": [{**PASS, "verdict": "HOLD"}]}, "BLOCKED"),
    (OK, {"verdicts": [PASS, {**PASS, "id": 2, "symbol": "BSE:X", "verdict": "HOLD"}]}, "BLOCKED"),
    (OK, {"verdicts": []}, "INCOMPLETE"),
    (OK, {"emergency_stop": True}, "BLOCKED"),
    (OK, {"news_block": {"tier": "CONFIRMED_CRITICAL"}}, "BLOCKED"),
    (OK, {"intel_hold": True}, "BLOCKED"),
    (OK, {"news_checked": False}, "MONITOR"),
    (OK, {"entry_cutoff": NOW - 1}, "ALERT"),
])
def test_approvals_and_gates_still_required_for_every_horizon(horizon, research, g, want):
    assert b.consolidate(dos(horizon), research, gates(**g), freshness="FRESH", now=NOW).status == want


def test_read_gates_reports_only_authorized_strategies(tmp_path):
    from backend import intelligence
    store = Store(str(tmp_path / "s.db"))
    sb.authorize(store, "swing")
    with store.connect() as c:
        c.executescript(intelligence.SCHEMA)
        assert b.read_gates(c, store, "NSE:X", None, now=NOW, news_block=None).authorized == {"swing"}


def test_engine_hints_cover_every_horizon_with_latest_status():
    import sqlite3
    c = sqlite3.connect(":memory:")
    c.executescript(b.SCHEMA)
    E = lambda s, h, st, t: b.record_outcome(c, b.Outcome(s, h, st, [], {}), "fp", now=NOW - t)
    E("A", "intraday", "ENGINE_ELIGIBLE", 100)
    E("S", "swing", "ENGINE_ELIGIBLE", 10)
    E("M", "multibagger", "ENGINE_ELIGIBLE", 20)
    E("M", "multibagger", "BLOCKED", 5)  # later block on the same evidence wins
    assert b.engine_hints(c, now=NOW) == {"S": "swing", "A": "intraday"}


# --- Config ----------------------------------------------------------------------------------------------------------

def test_defaults_off_and_validation():
    book = sb.StrategyBook()
    assert set(book.strategies) == set(HORIZONS) and not any(s.authorized for s in book.strategies.values())
    with pytest.raises(ValueError):
        sb.Strategy(min_hold_days=5, max_hold_days=1)
    with pytest.raises(ValueError):
        sb.Strategy(min_reward_risk=1.0)  # never below core's 1.5 floor
    with pytest.raises(ValueError):
        sb.StrategyBook(strategies={**book.strategies, "swing": sb.Strategy(max_hold_days=0)})


def test_settings_api_roundtrip_and_rejects_bad_input(tmp_path, monkeypatch):
    store = Store(str(tmp_path / "api.db"))
    monkeypatch.setattr(server, "store", store)
    client = TestClient(server.app, base_url="http://localhost")
    body = client.get("/api/strategies").json()
    assert body["strategies"]["swing"]["authorized"] is False
    body["strategies"]["swing"].update(authorized=True, capital_rupees=2000)
    assert client.put("/api/strategies", json=body).status_code == 200
    assert client.get("/api/strategies").json()["strategies"]["swing"]["capital_rupees"] == 2000
    body["strategies"]["swing"]["max_trade_risk_rupees"] = 9999
    assert client.put("/api/strategies", json=body).status_code == 422
    with store.connect() as c:
        assert c.execute("SELECT 1 FROM audit_log WHERE event='strategy_book_applied'").fetchone()


# --- Execution (core) ------------------------------------------------------------------------------------------------

@pytest.fixture
def store(tmp_path):
    return Store(str(tmp_path / "strat.db"))


def session_for(store):
    return authorize(store, SessionSettings(mode="paper", capital_rupees=10000, max_position_risk_rupees=250),
                     int(time()) + 3600)


def auto(store, session, rid, symbol="INFY", strategy="swing", price=100, quantity=1, managed=(95, 110), **kw):
    seed_pass(store, symbol, rid)
    return execute(store, symbol, "BUY", quantity, price, rid, issuer="INE000TEST01", managed=managed,
                   session_id=session, strategy=strategy, **kw)


def test_unauthorized_strategy_never_enters(store):
    session = session_for(store)
    sb.authorize(store, "intraday")  # another strategy's authorization does not carry over
    with pytest.raises(ValueError, match="Strategy swing is not authorized"):
        auto(store, session, "s1")
    assert store.orders() == []


def test_capital_and_position_limits_are_per_strategy(store):
    session = session_for(store)
    sb.authorize(store, "swing", capital_rupees=150, max_positions=2)
    sb.authorize(store, "long_term", capital_rupees=1000)
    from backend.cash_equity_costs import EquityInstrument
    nse = EquityInstrument(exchange="NSE", isin="INE009A01021")
    assert auto(store, session, "s1", instrument=nse)["status"] == "FILLED"
    with pytest.raises(ValueError, match="Strategy swing capital allocation reached"):
        auto(store, session, "s2", symbol="TCS")
    assert auto(store, session, "l1", symbol="TCS", strategy="long_term", managed=(85, 130))["status"] == "FILLED"
    with pytest.raises(ValueError, match="Strategy long_term position limit reached"):
        auto(store, session, "l2", symbol="WIPRO", strategy="long_term", managed=(85, 130))
    with store.connect() as c:
        assert dict(c.execute("SELECT symbol,horizon FROM paper_position_strategy").fetchall()) == {"INFY": "swing", "TCS": "long_term"}
        assert c.execute("SELECT terms->>'product' FROM paper_position_terms WHERE symbol='INFY'").fetchone()[0] == "delivery"


def test_per_trade_risk_limit_bounds_sizing(store):
    session = session_for(store)
    sb.authorize(store, "swing", capital_rupees=10000, max_trade_risk_rupees=10)
    fill = auto(store, session, "s1", price=1000, quantity=None, managed=(999, 1200), sizing_volume=1_000_000)
    assert fill["sizing"]["loss_budget_paise"] == 1000  # strategy ₹10, not the session's ₹250
    assert fill["sizing"]["estimated_stop_loss_paise"] <= 1000


def test_investor_gate_still_required_when_strategy_authorized(store):
    session = session_for(store)
    sb.authorize(store, "multibagger")
    with pytest.raises(ValueError, match="Investor gate"):
        execute(store, "INFY", "BUY", 1, 100, "m1", issuer="INE000TEST01", managed=(85, 150), session_id=session,
                strategy="multibagger")
    store.set_setting("emergency_stop", "true")
    with pytest.raises(ValueError, match="Emergency stop"):
        auto(store, session, "m2", strategy="multibagger", managed=(85, 150))
    assert store.orders() == []


# --- Holding-period exits --------------------------------------------------------------------------------------------

def protect_engine(price):
    feed = UpstoxMarket()
    feed.connection = "CONNECTED"
    feed.accept_frame(packet(price=price), {EQUITY_KEY: "INFY"})
    return Engine(feed, Providers())


def backdate(store, days):
    with store.connect() as c:
        c.execute("UPDATE paper_position_strategy SET entered=entered-?", (days * sb.DAY,))


def test_time_exit_at_max_holding_period(store):
    session = session_for(store)
    sb.authorize(store, "swing", max_hold_days=3, min_hold_days=1)
    auto(store, session, "s1")
    engine = protect_engine(100)  # price inside stop/target: no protective trigger
    engine.protect(store)
    assert len(store.positions()) == 1
    backdate(store, 3)
    engine.protect(store)
    assert store.positions() == [] and [o["side"] for o in store.orders()] == ["SELL", "BUY"]
    with store.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM paper_position_strategy").fetchone()[0] == 0


def test_target_waits_for_min_hold_but_stop_never_does(store):
    session = session_for(store)
    sb.authorize(store, "swing", max_hold_days=30, min_hold_days=2)
    auto(store, session, "s1")
    protect_engine(111).protect(store)  # target hit on day 0: held
    assert len(store.positions()) == 1
    backdate(store, 2)
    protect_engine(111).protect(store)
    assert store.positions() == []
    auto(store, session, "s2")
    protect_engine(94).protect(store)  # stop hit inside min hold: protective exit still fires
    assert store.positions() == []


# --- Engine end to end -----------------------------------------------------------------------------------------------

def run_candidate(store, strategy):
    config = EngineConfig(running=True, entries_paused=False, mode="paper")
    save_engine(store, config)
    feed = UpstoxMarket()
    feed.connection = "CONNECTED"
    feed.accept_frame(packet(price=100), {EQUITY_KEY: "INFY"})
    engine = Engine(feed, Providers())
    roles = []

    async def evidence(*_):
        return {"symbol": "INFY", "issuer": "INE009A01021", "evidence": {
            "market": {"bars": [{"volume": 1_000, "close": p} for p in [90, 95, 99]]}, "fundamental": {}, "news": {}},
            "investor_analysis": {"earnings": {"data_state": "FRESH", "age_days": 40, "reporting_period_end": "2026-09-30"},
                                  "red_flags": []}}

    async def review(_store, role, *_):
        roles.append(role)
        key = {"News": "news", "Fundamental Research": "fundamental"}.get(role, "market")
        return Review(decision="APPROVE", evidence=[key], rationale="Test", limitations="Test", objections=[]), 1, None

    engine.evidence, engine.review = evidence, review
    session = authorize(store, SessionSettings(mode="paper"), int(time()) + 7200)
    row = {"symbol": "INFY", "price": 100, "momentum_score": 90, "strategy": strategy}
    asyncio.run(engine.candidate(store, config, row, str(uuid4()), session_id=session))
    return roles


def test_engine_entry_requires_the_candidate_strategy_authorization(store):
    sb.authorize(store, "intraday")
    assert len(run_candidate(store, "swing")) == 5  # all five specialists still ran
    assert store.orders() == []
    with store.connect() as c:
        assert "Strategy swing is not authorized" in c.execute(
            "SELECT detail FROM audit_log WHERE event='risk_rejected' ORDER BY id DESC").fetchone()[0]


def test_engine_entry_uses_strategy_exits(store):
    sb.authorize(store, "swing", stop_pct=5, target_pct=12)
    run_candidate(store, "swing")
    assert [o["side"] for o in store.orders()] == ["BUY"]
    with store.connect() as c:
        stop, target = c.execute("SELECT stop,target FROM managed_positions WHERE symbol='INFY'").fetchone()
        assert (round(stop, 2), round(target, 2)) == (95.0, 112.0)
        assert c.execute("SELECT horizon FROM paper_position_strategy").fetchone()[0] == "swing"
