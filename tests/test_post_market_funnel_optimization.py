"""Comprehensive tests for post-market trade funnel optimization (isolated, PAPER/FREE_ONLY)."""
from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
from time import time

from backend import app as server
from backend.ai_router import ModelProfile, RouterSettings
from backend.core import SCHEMA_VERSION, Store
from backend.engine import EngineConfig, Review, apply_news_policy, intraday_entry_guard
from backend.external_evidence import cloud_bundle
from backend.funnel_optimization import (
    build_session_config_snapshot,
    classify_news_evidence,
    detect_session_config_drift,
    effective_session_defaults,
    is_opening_window,
    opening_admission_cap,
    provider_aware_concurrency,
    rank_opening_candidates,
    resolve_evidence_disagreements,
    route_candidate_strategies,
)
from backend.investor_analysis import ownership_view, red_flags
from backend.learning.schema import TABLE_NAMES
from backend.lifecycle import IST, SessionSettings, active_session, authorize, enqueue
from backend.strategy_book import Strategy, load as load_book, save as save_book
from backend.trading_mode import REAL_ORDERS_PERMITTED


def _strategies_fixture():
    return {
        "intraday": Strategy(
            authorized=True, capital_rupees=None, max_positions=3, max_trade_risk_rupees=154,
            min_hold_days=0, max_hold_days=0, min_score=70, min_reward_risk=1.7, stop_pct=2.0, target_pct=4.5,
        ),
        "swing": Strategy(
            authorized=True, capital_rupees=None, max_positions=3, max_trade_risk_rupees=250,
            min_hold_days=1, max_hold_days=20, min_score=65, min_reward_risk=1.6, stop_pct=5.0, target_pct=10.0,
        ),
        "short_term": Strategy(
            authorized=True, capital_rupees=None, max_positions=2, max_trade_risk_rupees=250,
            min_hold_days=7, max_hold_days=60, min_score=68, min_reward_risk=1.8, stop_pct=8.0, target_pct=16.0,
        ),
        "long_term": Strategy(
            authorized=True, capital_rupees=None, max_positions=2, max_trade_risk_rupees=250,
            min_hold_days=90, max_hold_days=365, min_score=72, min_reward_risk=2.0, stop_pct=12.0, target_pct=30.0,
        ),
        "multibagger": Strategy(
            authorized=False, capital_rupees=None, max_positions=1, max_trade_risk_rupees=238,
            min_hold_days=365, max_hold_days=1825, min_score=75, min_reward_risk=2.5, stop_pct=15.0, target_pct=45.0,
        ),
    }


def _approve_news():
    return Review(decision="APPROVE", evidence=["news"], rationale="ok", limitations="none", objections=[])


# 1. Opening Queue --------------------------------------------------------------------------

def test_opening_window_ranking_stale_rejection_and_dedupe():
    now_ts = int(datetime(2026, 12, 30, 9, 30, tzinfo=IST).timestamp())
    now_ist = datetime.fromtimestamp(now_ts, IST)
    assert is_opening_window(now_ist) is True
    assert is_opening_window(datetime(2026, 12, 30, 10, 5, tzinfo=IST)) is False

    strats = _strategies_fixture()
    rows = [
        {"symbol": "STALECO", "source": "LIVE", "trade_time": now_ts - 120, "momentum_score": 95, "spread": 0.001, "turnover": 6e7},
        {"symbol": "LIQBEST", "source": "LIVE", "trade_time": now_ts - 2, "momentum_score": 88, "spread": 0.0005, "turnover": 8e7, "has_cached_financials": True, "completed_bars": 8},
        {"symbol": "LIQBEST", "source": "LIVE", "trade_time": now_ts - 40, "momentum_score": 82, "spread": 0.004, "turnover": 2e6, "has_cached_financials": False, "completed_bars": 2},
        {"symbol": "WEAKLIQ", "source": "LIVE", "trade_time": now_ts - 10, "momentum_score": 84, "spread": 0.005, "turnover": 5e5, "has_cached_financials": False, "completed_bars": 2},
    ]
    ranked, dropped = rank_opening_candidates(rows, strategies=strats, hints={"LIQBEST": "intraday"}, now_ts=now_ts, now_ist=now_ist)
    assert [d["symbol"] for d in dropped] == ["STALECO"]
    assert dropped[0]["reason"] == "STALE_QUOTE"
    # Deduplicated LIQBEST keeps higher-quality snapshot and ranks first.
    assert [r["symbol"] for r in ranked] == ["LIQBEST", "WEAKLIQ"]
    assert ranked[0]["momentum_score"] == 88
    assert ranked[0]["admission_score"] > ranked[1]["admission_score"]


def test_opening_admission_cap_and_provider_aware_concurrency(tmp_path: Path):
    store = Store(str(tmp_path / "conc.db"))
    rs = RouterSettings(
        mode="free",
        paid_authorized=False,
        profiles=[
            ModelProfile(provider="gemini", model="gemini-3.5-flash", enabled=True, tier="free", daily_requests=500, complex=True),
            ModelProfile(provider="groq", model="qwen/qwen3.8-27b", enabled=True, tier="free", daily_requests=100, complex=True),
        ],
    )
    store.set_setting("ai_router", rs.model_dump_json())
    eff = provider_aware_concurrency(store, base_max=2, hard_cap=4)
    assert eff == 3  # gemini (2) + groq (1)

    # Opening burst of 68 candidates is capped so queue stays drainable (<= 2 * concurrency).
    assert opening_admission_cap(20, queued_open=0, concurrency=eff, is_opening=True) == 6
    assert opening_admission_cap(20, queued_open=5, concurrency=eff, is_opening=True) == 1
    assert opening_admission_cap(20, queued_open=6, concurrency=eff, is_opening=True) == 0
    # Outside opening window, base capacity is preserved.
    assert opening_admission_cap(20, queued_open=6, concurrency=eff, is_opening=False) == 20


def test_lifecycle_enqueue_prevents_duplicate_active_symbol_and_records_strategy(tmp_path: Path):
    store = Store(str(tmp_path / "enq.db"))
    store.init()
    now = int(time())
    authorize(store, SessionSettings(mode="paper", ai_calls=50), now + 7200, now=now)
    sess = active_session(store)
    id1 = enqueue(store, sess, {"symbol": "INFY", "price": 1500.0, "momentum_score": 85, "strategy": "swing"}, now=now)
    id2 = enqueue(store, sess, {"symbol": "INFY", "price": 1501.0, "momentum_score": 86, "strategy": "swing", "trade_time": now + 1}, now=now + 1)
    assert id1 is not None
    assert id2 is None  # duplicate active task prevented
    with store.connect() as conn:
        strat = conn.execute("SELECT strategy FROM opportunity_records WHERE id=?", (id1,)).fetchone()[0]
    assert strat == "swing"


# 2. Multi-Strategy Independent Routing -----------------------------------------------------

def test_multi_strategy_routing_post_1400_and_multibagger_research_only():
    strats = _strategies_fixture()
    cfg = EngineConfig()
    post_1400 = datetime(2026, 12, 30, 14, 25, tzinfo=IST)
    row = {"symbol": "MPIMANIPAL", "price": 500.0, "spread": 0.001, "momentum_score": 87.3, "strategy": "intraday"}

    res = route_candidate_strategies(
        row, strats, now_ist=post_1400, config=cfg, live_session=True, cash_paise=5_000_000,
    )
    assert res["per_strategy"]["intraday"]["reason"] == "LATE_INTRADAY_CUTOFF"
    # Non-intraday authorized strategies are NOT blocked by intraday 14:00 cutoff!
    assert res["executable"] is True
    assert res["selected_horizon"] in ("swing", "short_term", "long_term")
    assert res["per_strategy"]["multibagger"]["executable"] is False
    assert res["per_strategy"]["multibagger"]["research_only"] is True
    assert "multibagger" in res["research_only_horizons"]

    # Anti-chase guard remains strict for intraday!
    ok, code, _ = intraday_entry_guard("intraday", {"vwap_distance_pct": 2.6}, config=cfg, now_ist=datetime(2026, 12, 30, 10, 30, tzinfo=IST), live_session=True)
    assert (ok, code) == (False, "OVEREXTENDED_VWAP")

    # Already-held symbol cannot emit duplicate entry.
    held_res = route_candidate_strategies(
        row, strats, now_ist=post_1400, config=cfg, live_session=True, open_positions={"MPIMANIPAL"}, cash_paise=5_000_000,
    )
    assert held_res["executable"] is False
    assert held_res["rejection_reason"] == "ALREADY_HELD"


# 3. News Specialist 5-Class Classification -------------------------------------------------

def test_news_five_class_classification_and_policy():
    # Routine official filing -> no spurious NEWS_UNVERIFIED objection.
    routine_refs = {
        "news": {
            "articles": [{"kind": "filing", "title": "Board meeting intimation for routine compliance", "verified": True}],
            "headlines": {"items": []},
        }
    }
    rc = classify_news_evidence(routine_refs, symbol="CGCL")
    assert rc["counts"]["ROUTINE_FILING"] == 1
    assert rc["routine_or_sector_only"] is True
    out, reasons = apply_news_policy({"News": _approve_news()}, routine_refs)
    assert out["News"].decision == "APPROVE" and reasons == []

    # Non-adverse sector headline (like ASTRAMICRO HAL/BEL/BDL check) -> SECTOR_LEVEL, not adverse.
    sector_refs = {
        "news": {
            "articles": [],
            "headlines": {"items": [{"title": "Defence sector policy review scheduled", "verified": False, "stance": "neutral", "category": "sector", "story_id": 1}]},
        }
    }
    sc = classify_news_evidence(sector_refs, symbol="ASTRAMICRO")
    assert sc["counts"]["SECTOR_LEVEL"] == 1
    assert sc["routine_or_sector_only"] is True
    out_s, reasons_s = apply_news_policy({"News": _approve_news()}, sector_refs)
    assert out_s["News"].decision == "APPROVE" and reasons_s == []

    # Unverified positive media claim -> STILL blocked (HOLD + positive claim not verified).
    unv_refs = {
        "news": {
            "articles": [],
            "headlines": {"items": [{"title": "XYZ bags massive order says sources", "verified": False, "stance": "positive", "category": "contracts", "story_id": 2}]},
        }
    }
    uc = classify_news_evidence(unv_refs, symbol="XYZ")
    assert uc["counts"]["UNVERIFIED_CLAIM"] == 1 and uc["routine_or_sector_only"] is False
    out_u, reasons_u = apply_news_policy({"News": _approve_news()}, unv_refs)
    assert out_u["News"].decision == "HOLD" and reasons_u == ["positive claim not verified"]

    # Adverse news -> strictly escalated.
    adv_refs = {
        "news": {
            "articles": [{"kind": "filing", "title": "SEBI probe initiated for accounting irregularity", "verified": True}],
            "headlines": {"items": []},
        }
    }
    ac = classify_news_evidence(adv_refs, symbol="BADCO")
    assert ac["counts"]["ADVERSE_NEWS"] == 1 and ac["has_adverse"] is True and ac["routine_or_sector_only"] is False
    out_a, reasons_a = apply_news_policy({"News": _approve_news()}, adv_refs)
    assert out_a["News"].decision == "HOLD" and reasons_a


# 4. Critical Review Provenance & Disagreement Resolution -----------------------------------

def test_critical_review_promoter_provenance_and_disagreement_resolution():
    own = ownership_view(
        [{"category": "Promoters", "history": [{"period": "Dec 2026", "value": 41.5}, {"period": "Sep 2026", "value": 50.0}]}],
        retrieved_at="2026-12-30T04:00:00Z",
    )
    flags = red_flags({}, own, [])
    assert len(flags) == 1 and flags[0]["code"] == "PROMOTER_STAKE_DOWN"
    prov = flags[0]["provenance"]
    assert prov["primary_source"] == "exchange_shareholding_filing"
    assert prov["latest_period"] == "Dec 2026" and prov["prior_period"] == "Sep 2026"
    assert prov["latest_value_pct"] == 41.5 and prov["prior_value_pct"] == 50.0
    assert prov["delta_pp"] == -8.5 and prov["comparable"] is True
    assert prov["source_retrieved_at"] == "2026-12-30T04:00:00Z"

    # Cloud projection preserves structured provenance safely.
    proj = cloud_bundle({"symbol": "CGCL", "evidence": {"red_flags": flags}})
    p_prov = proj["evidence"]["red_flags"][0]["provenance"]
    assert p_prov["delta_pp"] == -8.5 and p_prov["comparable"] is True and p_prov["latest_period"] == "Dec 2026"

    # CGCL-like confirmed promoter drop MUST stay UNRESOLVED_MATERIAL!
    ev_cgcl = {
        "symbol": "CGCL",
        "investor_analysis": {"red_flags": flags},
        "evidence": {"news": {"articles": [{"kind": "filing", "title": "Routine compliance filing", "verified": True}], "headlines": {"items": []}}},
    }
    res_cgcl = resolve_evidence_disagreements(ev_cgcl, votes={"Momentum": "APPROVE", "Fundamental Research": "APPROVE", "Quantitative": "APPROVE", "News": "HOLD", "Critical Review": "HOLD"})
    assert res_cgcl["status"] == "UNRESOLVED_MATERIAL"
    assert res_cgcl["unresolved_material"] is True
    assert len(res_cgcl["material_flags"]) == 1

    # Routine/sector-only News HOLD with zero material red flags resolves cleanly by provenance.
    ev_clean = {
        "symbol": "CLEANCO",
        "investor_analysis": {"red_flags": []},
        "evidence": {"news": {"articles": [], "headlines": {"items": [{"title": "Sector policy update", "verified": False, "stance": "neutral", "category": "sector", "story_id": 9}]}}},
    }
    res_clean = resolve_evidence_disagreements(ev_clean, votes={"Momentum": "APPROVE", "Fundamental Research": "APPROVE", "Quantitative": "APPROVE", "News": "HOLD", "Critical Review": "APPROVE"})
    assert res_clean["status"] == "RESOLVED_BY_PRIMARY_EVIDENCE"
    assert res_clean["unresolved_material"] is False


# 5. Session Config Snapshot & Drift --------------------------------------------------------

def test_session_config_snapshot_effective_defaults_and_drift(tmp_path: Path):
    store = Store(str(tmp_path / "sess_snap.db"))
    store.init()
    now = int(time())
    with store.connect() as conn:
        book = load_book(conn)
    book.strategies["swing"] = book.strategies["swing"].model_copy(update={"authorized": True, "max_trade_risk_rupees": 250})
    save_book(store, book)

    # Simulate stale pre-c86c76f session_defaults (max_position_risk_rupees=50)
    stale_defaults = SessionSettings(mode="paper", max_position_risk_rupees=50, ai_calls=500)
    store.set_setting("session_defaults", stale_defaults.model_dump_json())

    with store.connect() as conn:
        eff = effective_session_defaults(conn)
        assert eff["max_position_risk_rupees"] == 250
        assert any("max_position_risk_rupees:50->250" in item for item in eff["stale_defaults_reconciled"])

        # Legacy session row with no config_snapshot is flagged stale.
        legacy_row = {"opening": "{}", "settings": stale_defaults.model_dump_json()}
        legacy_drift = detect_session_config_drift(conn, legacy_row)
        assert legacy_drift["stale"] is True
        assert legacy_drift["has_snapshot"] is False
        assert "missing_config_snapshot" in legacy_drift["drift_items"]

    # New session records versioned hashed snapshot + audit event.
    fresh_cfg = SessionSettings(mode="paper", max_position_risk_rupees=250, ai_calls=500)
    sid = authorize(store, fresh_cfg, now + 7200, now=now)
    with store.connect() as conn:
        row = dict(conn.execute("SELECT * FROM trading_sessions WHERE id=?", (sid,)).fetchone())
        opening = json.loads(row["opening"])
        assert opening["config_snapshot"]["version"] == 1
        assert opening["config_snapshot"]["snapshot_hash"]
        aud = conn.execute("SELECT detail FROM audit_log WHERE event='session_config_snapshot_recorded' ORDER BY id DESC LIMIT 1").fetchone()
        assert aud is not None and json.loads(aud[0])["snapshot_hash"] == opening["config_snapshot"]["snapshot_hash"]
        drift_ok = detect_session_config_drift(conn, row)
        assert drift_ok["stale"] is False and drift_ok["has_snapshot"] is True

        # Modifying Strategy Book creates visible config drift.
        book2 = load_book(conn)
        book2.strategies["swing"] = book2.strategies["swing"].model_copy(update={"authorized": False})
    save_book(store, book2)
    with store.connect() as conn:
        drift_after = detect_session_config_drift(conn, row)
        assert drift_after["stale"] is True
        assert any("authorized_horizons" in x for x in drift_after["drift_items"])


# 6. Hard Safety Invariants -----------------------------------------------------------------

def test_funnel_optimization_preserves_safety_invariants():
    assert REAL_ORDERS_PERMITTED is False
    assert SCHEMA_VERSION == 18
    assert len(TABLE_NAMES) == 12
    # Confirm lifespan task creation count unchanged (16).
    app_src = Path(server.__file__).read_text(encoding="utf-8")
    lifespan_part = app_src.split("async def lifespan", 1)[1].split("\n@app.", 1)[0]
    assert lifespan_part.count("asyncio.create_task(") == 16
    assert build_session_config_snapshot is not None
