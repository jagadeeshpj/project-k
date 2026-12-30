"""End-to-end integration tests for NEXUS PRO complete learning loop + paid Gemini cap fix."""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx2
import pytest

from backend.ai_providers import ProviderConfig, Providers
from backend.core import Store
from backend.engine import engine_config
from backend.learning.accountability import record_prediction
from backend.learning.ai_invoker import build_free_only_ai_invoker
from backend.learning.config import enable_advisory_learning_flags, load_learning_settings
from backend.learning.distributed_learning import (
    build_main_brain_learning_handoff,
    run_distributed_learning_cycle,
)
from backend.learning.distributed_schema import ensure_distributed_learning_schema
from backend.learning.lessons import (
    list_lessons,
    record_lesson_retrieval,
    retrieval_impact_summary,
    retrieve_advisory_lessons,
)
from backend.learning.outcome_worker import evaluate_matured_outcomes
from backend.learning.pipeline_bridge import run_learning_pipeline_bridge
from backend.learning.routes import learning_router
from backend.learning.schema import ensure_learning_schema
from backend.lifecycle import IST, day_key
from backend.main_brain_allocator import build_state_payload, propose_and_record
from backend.split_key_router import PAID_USAGE_TABLE, SplitKeyConfig, SplitKeyRoleRouter, _ensure_paid_usage_table


def _make_store(tmp_path: Path, name: str = "e2e_learning.db") -> Store:
    s = Store(str(tmp_path / name))
    s.init()
    with s.connect() as conn:
        ensure_learning_schema(conn)
        ensure_distributed_learning_schema(conn)
    return s


def _seed_real_shaped_outcomes(store: Store, n: int = 45, *, avg_neg: bool = True, start_ts: int = 1798500000) -> None:
    """Seed realistic SHADOW candidate_outcomes for an isolated temp DB (never synthetic markers)."""
    with store.connect() as conn:
        for i in range(n):
            net_ret = -1.8 if (avg_neg and i % 4 != 0) else (0.9 if avg_neg else 1.5)
            conn.execute(
                """INSERT INTO candidate_outcomes(
                    symbol, candidate_id, state_at_decision, strategy, horizon,
                    reference_price, evaluated_at, ret_close_pct, ret_1d_pct,
                    mfe_pct, mae_pct, data_source, net_ret_1d_pct, cost_pct,
                    labeled_at, r_multiple
                ) VALUES (?, ?, 'REJECTED', 'verified-momentum', 'intraday', 100.0, ?, ?, ?, 1.2, 2.3, 'SHADOW_candle_cache:5m', ?, 0.27, ?, ?)""",
                (f"STK{i % 10}", f"opp-{i}", start_ts + i * 300, net_ret, net_ret, net_ret, start_ts + i * 300 + 60, round(net_ret / 2.0, 4)),
            )


def test_paid_gemini_cap_false_alarm_fixed_under_free_only(tmp_path: Path):
    store = _make_store(tmp_path)
    pm = Providers(transport=httpx2.MockTransport(lambda _r: httpx2.Response(200, json={})))
    pm.add_extra_key(store, "gemini", "AIzaPAID_SLOT1_0000000002", label="Paid", tier="paid", role_scope="main_agent", monthly_cap_inr=950)
    pm.add_extra_key(store, "gemini", "AIzaFREE_SLOT1_0000000001", label="Free", tier="free")
    with store.connect() as conn:
        _ensure_paid_usage_table(conn)
        conn.execute(
            f"INSERT INTO {PAID_USAGE_TABLE}(provider, model, day_ist, tokens, cost_inr, currency, created_at) "
            "VALUES ('gemini_paid', 'gemini-3.5-flash', ?, 5000, 21.6078, 'INR', unixepoch())",
            (day_key(),),
        )
    st = SplitKeyRoleRouter(SplitKeyConfig()).status(store, providers=pm)
    assert st["free_only_enforced"] is True
    assert st["paid_budget_locked"] is True
    assert st["paid_budget_lock_reason"] == "free_only_enforced"
    # ₹21.61 < ₹950 cap -> paid_cap_reached MUST be False (no false BUDGET LOCKED alarm).
    assert st["paid_cap_reached"] is False

    # When cumulative spend actually hits ₹950+, paid_cap_reached becomes True.
    with store.connect() as conn:
        _ensure_paid_usage_table(conn)
        conn.execute(
            f"INSERT INTO {PAID_USAGE_TABLE}(provider, model, day_ist, tokens, cost_inr, currency, created_at) "
            "VALUES ('gemini_paid', 'gemini-3.5-flash', ?, 50000, 950.0, 'INR', unixepoch())",
            (day_key(),),
        )
    st_hit = SplitKeyRoleRouter(SplitKeyConfig()).status(store, providers=pm)
    assert st_hit["paid_cap_reached"] is True


def test_free_only_ai_invoker_blocks_paid_and_fails_over_groq_to_gemini(tmp_path: Path):
    store = _make_store(tmp_path)
    seen: list[str] = []

    def handler(req: httpx2.Request) -> httpx2.Response:
        seen.append(str(req.url))
        if "groq.com" in str(req.url):
            return httpx2.Response(429, json={"error": {"message": "rate limit"}})
        return httpx2.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps({"summary": "ok free summary", "findings": ["f1"], "cautions": []})}}],
                "usage": {"prompt_tokens": 40, "completion_tokens": 20},
            },
        )

    pm = Providers(transport=httpx2.MockTransport(handler))
    pm.secret("groq").save("gsk_FREE_TEST_KEY_000001")
    pm.secret("gemini").save("AIzaFREE_TEST_KEY_000001")
    with store.connect() as conn:
        _ensure_paid_usage_table(conn)
        conn.execute("INSERT OR REPLACE INTO settings VALUES('ai_provider:groq', ?)", (ProviderConfig(enabled=True, free_tier_confirmed=True, model="openai/gpt-oss-120b").model_dump_json(),))
        conn.execute("INSERT OR REPLACE INTO settings VALUES('ai_provider:gemini', ?)", (ProviderConfig(enabled=True, free_tier_confirmed=True, model="gemini-3.5-flash-lite").model_dump_json(),))

    invoker = build_free_only_ai_invoker(store, providers=pm)

    # Hard block on paid provider/tier at final boundary.
    with pytest.raises(PermissionError):
        invoker({"provider": "gemini_paid", "model": "gemini-3.5-flash", "tier": "paid"}, "STRATEGY_CONDITIONS", {})
    with pytest.raises(PermissionError):
        invoker({"provider": "gemini", "model": "gemini-3.5-flash", "tier": "paid"}, "STRATEGY_CONDITIONS", {})
    assert seen == []

    # Real distributed failover: Groq 429 -> Gemini free succeeds.
    _seed_real_shaped_outcomes(store, n=35)
    with store.connect() as conn:
        from backend.ai_router import ModelProfile, RouterSettings
        rs = RouterSettings(
            mode="free",
            paid_authorized=False,
            automatic=True,
            profiles=[
                ModelProfile(provider="groq", model="openai/gpt-oss-120b", tier="free", complex=True, json_mode=True, daily_requests=95),
                ModelProfile(provider="gemini", model="gemini-3.5-flash-lite", tier="free", complex=True, json_mode=True, daily_requests=1000),
            ],
        )
        conn.execute("INSERT OR REPLACE INTO settings VALUES('ai_router', ?)", (rs.model_dump_json(),))

    market_ts = datetime(2026, 12, 30, 11, 30, tzinfo=IST).timestamp()
    out = run_distributed_learning_cycle(store, ai_invoke=invoker, now_ts=market_ts, advisory_mode=True)
    assert out["ran"] is True
    assert out["ai_completed"] >= 1
    assert any("generativelanguage.googleapis.com" in u for u in seen)
    with store.connect() as conn:
        assert conn.execute(f"SELECT COUNT(*) FROM {PAID_USAGE_TABLE}").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM learning_provider_usage WHERE status='SUCCESS'").fetchone()[0] >= 1


def test_full_e2e_learning_lifecycle_and_restart_persistence(tmp_path: Path):
    db_path = tmp_path / "lifecycle.db"
    store = Store(str(db_path))
    store.init()

    # 1. Enable flags via existing audited settings mechanism.
    flags = enable_advisory_learning_flags(store, actor="test_operator")
    assert flags == {"advisory_notes_enabled": True, "agent_predictions_enabled": True}
    with store.connect() as conn:
        ls = load_learning_settings(conn)
        assert ls.advisory_notes_enabled is True and ls.agent_predictions_enabled is True
    assert engine_config(store).agent_predictions_enabled is True
    assert engine_config(store).learning_advisory_notes_enabled is True

    # 2. Seed real-shaped outcomes + unmatured opportunity + matured prediction with real bar.
    base_ts = int(datetime(2026, 12, 29, 10, 0, tzinfo=IST).timestamp())
    _seed_real_shaped_outcomes(store, n=40, avg_neg=True, start_ts=base_ts - 86400)
    with store.connect() as conn:
        _ensure_paid_usage_table(conn)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS discovery_catalog (instrument_key TEXT PRIMARY KEY, symbol TEXT, exchange TEXT, eligible INTEGER, active INTEGER, first_seen TEXT, last_seen TEXT)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS candle_cache_bars (instrument_key TEXT, interval TEXT, time INTEGER, trade_date TEXT, open REAL, high REAL, low REAL, close REAL, volume INTEGER, PRIMARY KEY(instrument_key, interval, time))"
        )
        conn.execute(
            "INSERT OR REPLACE INTO discovery_catalog VALUES('NSE_EQ|RELIANCE','RELIANCE','NSE',1,1,'2026-12-01','2026-12-30')"
        )
        # Entry bar and matured +1h exit bar for RELIANCE; NOBARS has no bars (must NOT fabricate).
        conn.execute("INSERT INTO candle_cache_bars VALUES('NSE_EQ|RELIANCE','5m',?,'2026-12-29',100,103,99,102,10000)", (base_ts,))
        conn.execute("INSERT INTO candle_cache_bars VALUES('NSE_EQ|RELIANCE','5m',?,'2026-12-29',102,105,101,104,12000)", (base_ts + 3600,))
        conn.execute(
            "INSERT OR IGNORE INTO trading_sessions(id, trading_day, state, started, ends, market_close, settings, opening) "
            "VALUES('s1','2026-12-29','PAUSED',?,?,?,'{}','{}')",
            (base_ts - 60, base_ts + 7200, base_ts + 7200),
        )
        for oid, sym in (("opp-mat", "RELIANCE"), ("opp-unmat", "RELIANCE"), ("opp-nobar", "NOBARS")):
            conn.execute(
                "INSERT INTO research_tasks(id,session_id,agent,symbol,type,priority,created,expires,attempts,state,evidence_version,payload,idempotency_key,available_at) "
                "VALUES(?,'s1','Main Brain',?,'EVALUATE',1,?,?,1,'LEASED','v1','{}',?,?)",
                (oid, sym, base_ts, base_ts + 3600, f"k-{oid}", base_ts),
            )
        conn.execute(
            "INSERT INTO opportunity_records(id, session_id, symbol, discovered, expires, reference_paise, strategy, state, evidence_links) "
            "VALUES('opp-mat','s1','RELIANCE',?,?,10200,'intraday','REJECTED','[]')",
            (base_ts, base_ts + 3600),
        )
        conn.execute(
            "INSERT INTO opportunity_records(id, session_id, symbol, discovered, expires, reference_paise, strategy, state, evidence_links) "
            "VALUES('opp-unmat','s1','RELIANCE',?,?,10200,'swing','REJECTED','[]')",
            (base_ts, base_ts + 3600),
        )
        conn.execute(
            "INSERT INTO opportunity_records(id, session_id, symbol, discovered, expires, reference_paise, strategy, state, evidence_links) "
            "VALUES('opp-nobar','s1','NOBARS',?,?,10200,'intraday','REJECTED','[]')",
            (base_ts, base_ts + 3600),
        )
        pred = record_prediction(
            store,
            symbol="RELIANCE",
            agent="Momentum",
            prediction={"direction": "UP", "probability": 0.72, "horizon": "intraday", "evidence_refs": ["market"]},
            data_source="SHADOW",
            conn=conn,
        )
        conn.execute("UPDATE learning_agent_predictions SET created_at=? WHERE id=?", (base_ts, int(pred["id"])))

    # 3. Automated outcome evaluation: scores matured RELIANCE, never fabricates NOBARS or unmatured swing.
    eval_ts = base_ts + 7200
    ev = evaluate_matured_outcomes(store, now_ts=eval_ts)
    assert ev["candidates_labeled"] == 1
    assert ev["predictions_scored"] == 1
    assert ev["skipped_unmatured"] >= 1
    assert ev["skipped_missing_bars"] >= 1
    # Idempotency check: second run adds zero duplicates.
    ev2 = evaluate_matured_outcomes(store, now_ts=eval_ts)
    assert ev2["candidates_labeled"] == 0
    assert ev2["predictions_scored"] == 0

    # 4. Run critic -> mistake ledger -> candidate lessons -> OOS validation (default thresholds untouched).
    br = run_learning_pipeline_bridge(store, now_ts=eval_ts, run_validation=True, limit=200)
    assert br["ran"] is True
    assert br["critic_created"] >= 1
    assert br["mistakes_created"] >= 1
    assert br["candidates_created"] >= 1
    assert br["validation"]["validated"] >= 1
    # Idempotency: re-running creates zero duplicate candidate lessons.
    br2 = run_learning_pipeline_bridge(store, now_ts=eval_ts, run_validation=True, limit=200)
    assert br2["candidates_created"] == 0

    # 5. Simulate daemon restart by reopening fresh Store on same SQLite file.
    reopened = Store(str(db_path))
    reopened.init()
    with reopened.connect() as conn:
        validated = list_lessons(conn, state="VALIDATED")
        assert len(validated) >= 1
        retrieved = retrieve_advisory_lessons(conn, horizon="intraday", require_enabled_flag=True, now=eval_ts)
        assert len(retrieved) >= 1
        assert retrieved[0]["validation_status"] == "VALIDATED"

        # 6. Main Brain distinguishes validated lessons from unverified advisory notes and never auto-authorizes.
        handoff = build_main_brain_learning_handoff(conn, now_ts=eval_ts)
        assert handoff["validated_lesson_count"] >= 1
        assert handoff["validated_lessons"][0]["label"].startswith("[VALIDATED LESSON #")
        assert handoff["auto_apply"] is False
        assert handoff["authorizes_strategy"] is False

        rid = record_lesson_retrieval(
            conn,
            consumer="engine_specialist:Momentum",
            symbol="RELIANCE",
            horizon="intraday",
            decision_id=999,
            validated_lesson_ids=[int(validated[0]["id"])],
            now=eval_ts,
        )
        assert rid > 0
        summary = retrieval_impact_summary(conn)
        assert summary["total"] == 1 and summary["with_validated_lessons"] == 1

    # Main Brain proposal logs retrieval cleanly and keeps strategy auth non-silent.
    prop = propose_and_record(reopened)
    assert prop["proposal_id"]
    with reopened.connect() as conn:
        assert retrieval_impact_summary(conn)["total"] >= 2
        st = build_state_payload(conn)
        assert st["learning_handoff"]["validated_lesson_count"] >= 1


def test_learning_status_surfaces_advisory_cycles_when_learning_runs_empty(tmp_path: Path):
    store = _make_store(tmp_path)
    _seed_real_shaped_outcomes(store, n=32)
    run_distributed_learning_cycle(store, ai_invoke=None, advisory_mode=True)

    app = FastAPI()
    app.include_router(learning_router(lambda: store, lambda _req: None))
    client = TestClient(app)
    r = client.get("/api/learning/status")
    assert r.status_code == 200
    body = r.json()
    assert body["state"] in ("WAITING_FOR_DATA", "IDLE")
    assert body["advisory_cycles_today"] >= 1
    assert body["last_cycle_source"] == "advisory_distributed"
    assert body["last_cycle_at"] is not None
    assert "state_reason" in body and body["state_reason"]


def test_shortlist_uses_verified_free_capacity_while_protecting_reserves(tmp_path: Path):
    from types import SimpleNamespace
    from time import time

    from backend.ai_router import ModelProfile, RouterSettings
    from backend.shortlist_config import ShortlistSettings
    from backend.shortlist_research import ResearchDispatcher, queue_health

    store = _make_store(tmp_path, "shortlist_free_cap.db")
    now = int(time())
    day_str = datetime.fromtimestamp(now, IST).strftime("%Y-%m-%d")

    rs = RouterSettings(
        mode="free",
        paid_authorized=False,
        providers_disabled=[],
        profiles=[
            ModelProfile(
                provider="gemini",
                model="gemini-3.5-flash",
                enabled=True,
                tier="free",
                daily_requests=1000,
                complex=True,
            ),
        ],
    )
    store.set_setting("ai_router", rs.model_dump_json())

    def _seed_shortlist_usage(conn, n: int) -> None:
        conn.execute(
            "INSERT OR IGNORE INTO research_runs(id,state,created,expires,settings) VALUES('r-prev','COMPLETE',?,?,?)",
            (now - 600, now + 3600, "{}"),
        )
        conn.execute(
            "INSERT OR IGNORE INTO shortlist_research_runs(research_id,day,created_at) VALUES('r-prev',?,?)",
            (day_str, now - 600),
        )
        conn.executemany(
            """INSERT INTO research_ai_requests(id,session_id,agent,symbol,provider,day,state,input_tokens,output_tokens,reserved_microusd,estimated_microusd,started)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            [(f"sl-{i}", "r-prev", "Momentum", "TEST", "gemini", day_str, "DONE", 100, 40, 0, 0, now - 600 + i) for i in range(n)],
        )

    def _seed_router_attempts(conn, count: int, start_idx: int) -> None:
        conn.executemany(
            """INSERT INTO ai_router_attempts(provider, model, agent, day, created, status, latency_ms, reason)
               VALUES (?,?,?,?,?,?,?,?)""",
            [("gemini", "gemini-3.5-flash", "Momentum", day_str, now - 10, "VALID", 500.0, None) for _ in range(count)],
        )

    started_syms: list[str] = []

    def fake_begin(_store, r_settings):
        sym = r_settings.symbols[0]
        started_syms.append(sym)
        rid = f"run-{sym}"
        with _store.connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO research_runs(id,state,created,expires,settings) VALUES(?,'RUNNING',?,?,?)",
                (rid, now, now + 3600, "{}"),
            )
        return rid

    settings = ShortlistSettings(
        ai_daily_calls=150,
        use_verified_free_capacity=True,
        outstanding_ai_jobs=3,
        market_ai_per_cycle=10,
    )
    disp = ResearchDispatcher(store, begin=fake_begin)

    # Phase 1: 398 shortlist calls already used vs ai_daily_calls=150, but 1000 verified free quota available.
    with store.connect() as conn:
        _seed_shortlist_usage(conn, 398)
        id_ord1 = disp.enqueue(conn, SimpleNamespace(symbol="ORDONE", horizon="intraday", fingerprint="fp-1"), trigger_key=None, now=now)
        qh1 = queue_health(conn, settings=settings, now=now)
        assert qh1["ai_daily_cap_source"] == "verified_free_capacity"
        assert qh1["ai_daily_cap"] == 1000
        assert qh1["dispatch_blocked_reason"] is None
        assert qh1["budget_free_for_ordinary"] == 1000 - 398 - 45

    started1 = disp.dispatch_ready(window="market", cycle_dispatched=0, emergency_stop=False, settings=settings, now=now)
    assert started1 == ["run-ORDONE"]
    with store.connect() as conn:
        assert conn.execute("SELECT state FROM shortlist_research WHERE id=?", (id_ord1,)).fetchone()[0] == "DISPATCHED"
        # Mark job complete so outstanding=0 for the reserve boundary test.
        conn.execute("UPDATE research_runs SET state='COMPLETE' WHERE id='run-ORDONE'")
        conn.execute("UPDATE shortlist_research SET state='DONE', completed_at=? WHERE id=?", (now, id_ord1))

    # Phase 2: Push real provider usage to 946/1000 (only 54 free calls left -> 54 - 45 = 9 < 10 -> BUDGET_RESERVED).
    with store.connect() as conn:
        _seed_router_attempts(conn, 946, 0)
        id_ord2 = disp.enqueue(conn, SimpleNamespace(symbol="ORDTWO", horizon="intraday", fingerprint="fp-2"), trigger_key=None, now=now)
        qh2 = queue_health(conn, settings=settings, now=now)
        assert qh2["ai_daily_cap_source"] == "verified_free_capacity"
        assert qh2["dispatch_blocked_reason"] == "BUDGET_RESERVED"
        assert qh2["budget_free_for_ordinary"] == 9

    assert disp.dispatch_ready(window="market", cycle_dispatched=0, emergency_stop=False, settings=settings, now=now) == []
    with store.connect() as conn:
        assert conn.execute("SELECT state FROM shortlist_research WHERE id=?", (id_ord2,)).fetchone()[0] == "QUEUED"
        disp.enqueue(conn, SimpleNamespace(symbol="RISKONE", horizon="intraday", fingerprint="fp-r1"), trigger_key="risk:alert1", now=now)

    # Priority risk: job CAN still use protected reserve.
    started_prio = disp.dispatch_ready(window="market", cycle_dispatched=0, emergency_stop=False, settings=settings, now=now)
    assert started_prio == ["run-RISKONE"]
    assert "ORDTWO" not in started_syms

    # Phase 3: Push real provider usage to 1000/1000 (0 remaining -> CAP_REACHED).
    with store.connect() as conn:
        _seed_router_attempts(conn, 54, 946)
        conn.execute("UPDATE research_runs SET state='COMPLETE' WHERE id='run-RISKONE'")
        conn.execute("UPDATE shortlist_research SET state='DONE', completed_at=? WHERE symbol='RISKONE'", (now,))
        qh3 = queue_health(conn, settings=settings, now=now)
        assert qh3["ai_daily_cap_source"] == "verified_free_capacity"
        assert qh3["dispatch_blocked_reason"] == "CAP_REACHED"


def test_lifecycle_pacing_reports_verified_free_total_budget_calls(tmp_path: Path, monkeypatch):
    from time import time

    from backend import app as server
    from backend.ai_router import ModelProfile, RouterSettings

    store = _make_store(tmp_path, "lifecycle_pacing.db")
    monkeypatch.setattr(server, "store", store)
    now = int(time())
    day_str = datetime.fromtimestamp(now, IST).strftime("%Y-%m-%d")

    rs = RouterSettings(
        mode="free",
        paid_authorized=False,
        providers_disabled=[],
        profiles=[
            ModelProfile(provider="gemini", model="gemini-3.5-flash", enabled=True, tier="free", daily_requests=2000, complex=True),
            ModelProfile(provider="groq", model="qwen/qwen3.8-27b", enabled=True, tier="free", daily_requests=335, complex=True),
        ],
    )
    store.set_setting("ai_router", rs.model_dump_json())
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO trading_sessions(id,trading_day,state,started,ends,market_close,settings,opening)
               VALUES('s-pac',?, 'PAUSED', ?, ?, ?, ?, '{}')""",
            (day_str, now - 60, now + 3600, now + 3600, json.dumps({"ai_calls": 500})),
        )
        conn.executemany(
            """INSERT INTO ai_router_attempts(provider, model, agent, day, created, status, latency_ms, reason)
               VALUES (?,?,?,?,?,?,?,?)""",
            [("gemini", "gemini-3.5-flash", "Momentum", day_str, now - 5, "VALID", 400.0, None) for _ in range(524)],
        )

    client = TestClient(server.app, base_url="http://127.0.0.1")
    resp = client.get("/api/system/lifecycle")
    assert resp.status_code == 200
    pacing = resp.json()["pacing"]
    fp = resp.json()["free_providers"]
    assert fp["total_daily_cap"] == 2335
    assert pacing["total_budget_calls"] == 2335
    assert pacing["session_ai_calls_cap"] == 500
    assert pacing["used_calls"] == 524
    assert pacing["remaining_calls"] == 1811
    assert pacing["used_calls"] + pacing["remaining_calls"] == pacing["total_budget_calls"]
