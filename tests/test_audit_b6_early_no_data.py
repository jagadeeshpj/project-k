"""Tests for Task B6 early missing-financials skip and Task B5 cost-feasibility prescreen."""
import asyncio
import json
from time import time
from uuid import uuid4

from backend.ai_providers import Providers
from backend.core import Store
from backend.engine import Engine, EngineConfig, save_engine
from backend.lifecycle import SessionSettings, authorize
from backend.strategy_book import authorize as authorize_strategy
from backend.upstox import UpstoxMarket
from tests.test_upstox_engine import EQUITY_KEY, packet

CLEAN = {"earnings": {"data_state": "FRESH", "age_days": 30, "reporting_period_end": "2026-09-30"}, "red_flags": []}


def _run_case(tmp_path, monkeypatch, *, analysis, prescreen=False):
    store = Store(str(tmp_path / f"{uuid4().hex}.db"))
    authorize_strategy(store, "intraday")
    config = EngineConfig(running=True, entries_paused=False, mode="paper", provider="ollama",
                          cost_feasibility_prescreen=prescreen)
    save_engine(store, config)
    feed = UpstoxMarket()
    feed.connection = "CONNECTED"
    feed.accept_frame(packet(price=100), {EQUITY_KEY: "INFY"})
    engine = Engine(feed, Providers())
    ai_calls = []

    async def evidence(*_):
        return {
            "symbol": "INFY", "issuer": "INE009A01021", "investor_analysis": analysis,
            "evidence": {"market": {"bars": [{"volume": 1_000, "close": p} for p in [90, 95, 99]]},
                         "fundamental": {}, "news": {}},
        }

    async def complete(*_a, **_k):
        ai_calls.append(1)
        return json.dumps({"decision": "APPROVE", "evidence": ["market"], "rationale": "ok", "limitations": "none", "objections": []})

    monkeypatch.setattr(engine, "evidence", evidence)
    monkeypatch.setattr(engine.providers, "complete", complete)
    session_id = authorize(store, SessionSettings(mode="paper"), int(time()) + 3600)
    ident = str(uuid4())
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO research_tasks(id, session_id, agent, symbol, type, priority, created, expires, attempts, "
            "state, evidence_version, payload, idempotency_key, available_at) "
            "VALUES (?, ?, 'Main Brain', 'INFY', 'CANDIDATE', 1, ?, ?, 0, 'RUNNING', 'v1', '{}', ?, ?)",
            (ident, session_id, int(time()), int(time()) + 3600, ident, int(time())),
        )
    res = asyncio.run(engine.candidate(store, config, {"symbol": "INFY", "price": 100, "momentum_score": 90},
                                       ident, allow_entry=True, session_id=session_id))
    with store.connect() as conn:
        payload = json.loads(conn.execute("SELECT payload FROM research_tasks WHERE id=?", (ident,)).fetchone()[0])
        verdicts = conn.execute("SELECT verdict FROM investor_gate_verdicts WHERE candidate_id=?", (ident,)).fetchall()
    return store, res, ai_calls, payload, [v[0] for v in verdicts]


def test_b6_missing_quarterly_financials_skips_ai_and_records_gate(tmp_path, monkeypatch):
    store, res, ai_calls, payload, verdicts = _run_case(tmp_path, monkeypatch, analysis={"earnings": {"data_state": "MISSING"}, "red_flags": []})
    assert ai_calls == []
    assert res["action"] == "HOLD"
    assert payload.get("reason_code") == "INVESTOR_GATE_INSUFFICIENT_DATA"
    assert verdicts and verdicts[-1] != "PASS"
    assert store.orders() == []


def test_b5_cost_feasibility_prescreen_opt_in_skips_ai_when_infeasible(tmp_path, monkeypatch):
    store, res, ai_calls, payload, _ = _run_case(tmp_path, monkeypatch, analysis=CLEAN, prescreen=True)
    # default intraday 2%/4% with BASIC brokerage is structurally infeasible (net R:R < 1.5)
    assert ai_calls == []
    assert res["action"] == "HOLD"
    assert payload.get("reason_code") == "COST_INFEASIBLE"
    assert isinstance(payload.get("cost_feasibility"), dict)
    assert payload["cost_feasibility"]["feasible"] is False
    assert store.orders() == []


def test_b5_default_off_still_records_advisory_cost_feasibility(tmp_path, monkeypatch):
    _store, _res, ai_calls, payload, _ = _run_case(tmp_path, monkeypatch, analysis=CLEAN, prescreen=False)
    assert len(ai_calls) >= 1
    assert isinstance(payload.get("cost_feasibility"), dict)
    assert payload["cost_feasibility"]["feasible"] is False
