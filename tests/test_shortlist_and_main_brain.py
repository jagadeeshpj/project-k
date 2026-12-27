"""Regression tests for shortlist cutoff/stale-quote fixes and Main Brain <-> specialist comms."""
from __future__ import annotations

import asyncio
import json
import time
import uuid

import pytest

from backend.core import Store
from backend.engine import CriticalReview, Engine, EngineConfig, Review, save_engine
from backend.market_intelligence import MarketDiscovery
from backend.research import ResearchService
from backend.shortlist_config import ShortlistSettings
from backend.shortlist_pipeline import INTRADAY_QUOTE_AGE_S, ShortlistPipeline, _Cycle
from backend.shortlist_rank import Pool
from backend.shortlist_types import Candidate, Priority
from backend.upstox import UpstoxMarket


def _cand(horizon: str, idx: int, score: float) -> Candidate:
    return Candidate(horizon, f"NSE_EQ|INE{idx:05d}01", f"SYM{idx}", f"INE{idx:05d}01", score, {}, None)


def test_pool_does_not_deadlock_on_prior_100_cutoff_and_fills_open_stages():
    quotas = {"swing": {"pool": 10, "detail": 4, "ai": 2}}
    # Prior cycle ratcheted cutoffs to 100.0
    p = Pool(quotas, prior_cutoffs={"swing": {"detail": 100.0, "ai": 100.0}}, warmup=0, hysteresis=2.0)

    # First, even scores of 100.0 must be enterable (min(100.0, entry + hyst) prevents requiring 102.0)
    promos = p.offer(_cand("swing", 1, 100.0))
    assert any(x.stage == "detail" for x in promos)

    # Now offer 6 candidates in a lower current-cycle range (70..95).
    # Current cutoff replaces stale prior 100.0 once len(scores) >= quota.
    for i, sc in enumerate([95.0, 90.0, 85.0, 80.0, 75.0, 70.0], start=2):
        p.offer(_cand("swing", i, sc))

    filled = p.fill_open_stages("swing")
    assert len(p.members["swing"]["detail"]) == 4
    assert len(p.members["swing"]["ai"]) == 2
    assert p.members["swing"]["ai"] <= p.members["swing"]["detail"]
    top_scores = sorted((p.items["swing"][i].score for i in p.members["swing"]["detail"]), reverse=True)
    assert top_scores == [100.0, 95.0, 90.0, 85.0]
    assert all(pr.horizon == "swing" for pr in filled)


def test_pool_fill_open_stages_respects_warmup():
    quotas = {"swing": {"pool": 10, "detail": 4, "ai": 2}}
    p = Pool(quotas, warmup=50)
    p.offer(_cand("swing", 1, 90.0))
    assert p.fill_open_stages("swing") == []
    assert not p.members["swing"]["detail"]


def test_pipeline_fresh_quote_drops_stale_quotes():
    market = UpstoxMarket()
    p = ShortlistPipeline(market, None)
    now = int(p.clock.time())
    ctx = _Cycle("c1", "weekend_holiday", frozenset(), False, ShortlistSettings(), now, {})
    ctx.quotes["NSE_EQ|FRESH"] = {"price": 100.0, "trade_time": now - 10}
    ctx.quotes["NSE_EQ|STALE"] = {"price": 200.0, "trade_time": now - INTRADAY_QUOTE_AGE_S - 60}
    assert p._fresh_quote(ctx, "NSE_EQ|FRESH") is not None
    assert p._fresh_quote(ctx, "NSE_EQ|STALE") is None
    assert p._fresh_quote(ctx, "NSE_EQ|MISSING") is None


def test_engine_evaluate_candidate_cleans_main_brain_and_persists_critical_fields(tmp_path):
    store = Store(str(tmp_path / "eng.db"))
    save_engine(store, EngineConfig(provider="ollama", allow_cloud_market_evidence=False, clarification_rounds=0))
    market = UpstoxMarket()
    engine = Engine(market, None, None, MarketDiscovery(market))

    # 1. Cleanup on exception
    async def boom_evidence(*_a, **_kw):
        assert engine.active.get("Main Brain") == "INFY"
        raise RuntimeError("boom")

    engine.evidence = boom_evidence
    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(engine.evaluate_candidate(
            store, EngineConfig(provider="ollama"), {"symbol": "INFY", "momentum_score": 85.0},
            "cand-boom", allow_entry=False, session_id=None,
        ))
    assert "Main Brain" not in engine.active
    assert "Main Brain" not in engine.active_since

    # 2. Critical Review objections_checked and unresolved_risks persisted in decisions.reports
    async def ok_evidence(*_a, **_kw):
        return {
            "symbol": "TCS",
            "issuer": "INE467B01029",
            "evidence": {"market": {"quote": 4000.0}, "news": {"articles": []}, "fundamental": {}},
        }

    async def ok_review(_store, role, *_a, **_kw):
        if role == "Critical Review":
            return CriticalReview(
                decision="APPROVE",
                evidence=["market"],
                rationale="Reviewed all risks.",
                limitations="Mocked.",
                objections=[],
                objections_checked=["valuation_risk", "liquidity_risk"],
                unresolved_risks=[],
            ), 12, None
        return Review(
            decision="APPROVE",
            evidence=["market" if role != "News" and role != "Fundamental Research" else ("news" if role == "News" else "fundamental")],
            rationale="Looks solid.",
            limitations="Mocked.",
            objections=[],
        ), 10, None

    engine.evidence = ok_evidence
    engine.review = ok_review
    payload = asyncio.run(engine.evaluate_candidate(
        store, EngineConfig(provider="ollama", clarification_rounds=0),
        {"symbol": "TCS", "momentum_score": 82.0}, "cand-ok", allow_entry=False, session_id=None,
    ))
    assert "Main Brain" not in engine.active
    crit = next(r for r in payload["reports"] if r["agent"] == "Critical Review")
    assert crit["objections_checked"] == ["valuation_risk", "liquidity_risk"]
    assert crit["unresolved_risks"] == []


def test_research_analyse_persists_critical_fields_and_applies_news_policy(tmp_path):
    store = Store(str(tmp_path / "res.db"))
    market = UpstoxMarket()

    class DummyRouter:
        def __init__(self):
            self.assignments = {}

    router = DummyRouter()
    engine = Engine(market, None, router, MarketDiscovery(market))
    service = ResearchService(market, engine)

    now = int(time.time())
    rid = str(uuid.uuid4())
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO research_runs(id,state,created,expires,ended,settings,calendar,error) VALUES (?,?,?,?,NULL,?,?,NULL)",
            (rid, "RUNNING", now, now + 600,
             json.dumps({"mode": "individual", "minutes": 10, "symbols": ["INFY"], "ai_calls": 10,
                         "ai_paid_usd": "0", "ai_daily_usd": "0", "ai_monthly_usd": "0",
                         "shortlist": 5, "performance_profile": "balanced"}),
             json.dumps({"NSE": {"phase": "WEEKEND_HOLIDAY", "reference_date": "2026-12-24"}})),
        )
        conn.execute(
            "INSERT INTO historical_screen(run_id,symbol,instrument_key,name,state,score,metrics) VALUES (?,?,?,?,'RANKED',88,'{}')",
            (rid, "INFY", "NSE_EQ|INE009A01021", "Infosys"),
        )
        row = conn.execute("SELECT * FROM research_runs WHERE id=?", (rid,)).fetchone()
        item = conn.execute("SELECT * FROM historical_screen WHERE run_id=? AND symbol='INFY'", (rid,)).fetchone()

    async def fake_evidence(*_a, **_kw):
        return {
            "symbol": "INFY",
            "issuer": "INE009A01021",
            "evidence": {
                "market": {"quote": 1850.0},
                "news": {
                    "articles": [],
                    "headlines": {
                        "items": [
                            {
                                "story_id": "s1",
                                "title": "Material regulatory penalty notice",
                                "important": True,
                                "item_class": "exchange_filing",
                                "published_at": now - 100,
                            }
                        ]
                    },
                },
                "fundamental": {"reported_ratios": []},
            },
        }

    async def fake_review(_store, role, *_a, **_kw):
        if role == "Critical Review":
            return CriticalReview(
                decision="APPROVE",
                evidence=["market"],
                rationale="Checked objections.",
                limitations="Mock.",
                objections=[],
                objections_checked=["regulatory_check"],
                unresolved_risks=[],
            ), 5, None
        ev_key = "news" if role == "News" else ("fundamental" if role == "Fundamental Research" else "market")
        return Review(
            decision="APPROVE",
            evidence=[ev_key],
            rationale="Positive outlook.",
            limitations="Mock.",
            objections=[],
        ), 5, None

    engine.evidence = fake_evidence
    engine.review = fake_review
    asyncio.run(service.analyse(store, row, item))

    with store.connect() as conn:
        finding = conn.execute("SELECT reports FROM historical_findings WHERE run_id=? AND symbol='INFY'", (rid,)).fetchone()
        reports = json.loads(finding["reports"])
    crit = next(r for r in reports if r["agent"] == "Critical Review")
    assert crit["objections_checked"] == ["regulatory_check"]
    assert crit["unresolved_risks"] == []
    news = next(r for r in reports if r["agent"] == "News")
    # Unaddressed important headline must be downgraded by apply_news_policy from APPROVE -> HOLD
    assert news["state"] == "HOLD", f"Expected News downgrade to HOLD, got {news}"
