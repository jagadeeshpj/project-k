"""Tests for Task A7 data hygiene & Task A6 investment settings audit log."""

from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.ai_providers import Providers
from backend.core import Store
from backend.decision_routes import decision_router, is_legacy_synthetic_decision
from backend.investment import investment_router
from backend.lifecycle import day_key
from backend.split_key_router import PAID_PROVIDER_TAG, PAID_USAGE_TABLE, SplitKeyConfig, SplitKeyRoleRouter
from scripts.archive_synthetic_decisions import run_archive


def _make_store(tmp_path: Path, name: str = "a7.db") -> Store:
    store = Store(str(tmp_path / name))
    store.init()
    return store


def test_paid_budget_guard_isolates_inr_from_ai_usage_usd(tmp_path: Path):
    store = _make_store(tmp_path)
    cfg = SplitKeyConfig(
        paid_api_key="PAID-TEST-KEY",
        free_api_key="FREE-TEST-KEY",
        paid_daily_cap_inr=100.0,
        paid_monthly_cap_inr=1000.0,
        usd_to_inr=93.0,
    )
    router = SplitKeyRoleRouter(cfg)
    expected_ist_day = day_key()

    cost_inr = router.budget.record_usage(
        store,
        input_tokens=2000,
        output_tokens=1000,
        thoughts_tokens=500,
        model="gemini-3.8-flash",
    )
    assert cost_inr > 0

    with store.connect() as conn:
        ai_usage_rows = conn.execute("SELECT * FROM ai_usage").fetchall()
        inr_rows = conn.execute(f"SELECT * FROM {PAID_USAGE_TABLE}").fetchall()

    assert ai_usage_rows == []
    assert len(inr_rows) == 1
    assert inr_rows[0]["provider"] == PAID_PROVIDER_TAG
    assert inr_rows[0]["model"] == "gemini-3.8-flash"
    assert inr_rows[0]["day_ist"] == expected_ist_day
    assert inr_rows[0]["tokens"] == 3500
    assert inr_rows[0]["currency"] == "INR"
    assert inr_rows[0]["cost_inr"] == cost_inr
    assert isinstance(inr_rows[0]["created_at"], int)

    providers = Providers()
    usage = providers.usage(store, PAID_PROVIDER_TAG)
    assert usage["estimated_monthly_usd"] == 0.0
    assert usage["daily_tokens"] == 0
    assert usage["monthly_tokens"] == 0

    spend = router.budget.spend_summary(store)
    assert spend["day_ist"] == expected_ist_day
    assert spend["currency"] == "INR"
    assert spend["daily_inr"] == round(cost_inr, 4)


def test_split_key_router_status_reports_status_only(tmp_path: Path):
    store = _make_store(tmp_path)
    router = SplitKeyRoleRouter(SplitKeyConfig(paid_api_key="P", free_api_key="F"))
    status = router.status(store)
    assert status["active_in_engine_review"] is False
    assert status["status_only"] is True
    assert "status-only" in status["note"]
    assert "Engine.review()" in status["note"]
    assert status["usage_table"] == PAID_USAGE_TABLE
    assert status["usage_currency"] == "INR"


def test_decision_routes_excludes_legacy_synthetic_by_default(tmp_path: Path):
    store = _make_store(tmp_path)
    synth_reports = json.dumps([
        {"agent": "Momentum", "verdict": "BUY", "rationale": "ok"},
        {"agent": "News", "verdict": "HOLD", "rationale": "Neutral synthetic news baseline."},
    ])
    legacy_agent_reports = json.dumps([
        {"agent": "Momentum", "verdict": "BUY", "rationale": "ok"},
        {"agent": "Quant", "verdict": "BUY", "rationale": "old"},
    ])
    legacy_research_reports = json.dumps([
        {"agent": "Research", "verdict": "HOLD", "rationale": "old"},
    ])
    real_reports = json.dumps([
        {"agent": "Momentum", "verdict": "HOLD", "rationale": "ok"},
        {"agent": "Fundamental Research", "verdict": "HOLD", "rationale": "ok"},
        {"agent": "Quantitative", "verdict": "HOLD", "rationale": "ok"},
    ])

    with store.connect() as conn:
        conn.execute(
            "INSERT INTO decisions(symbol,score,action,reports,created_at) VALUES ('INFY',73,'BUY',?,'2026-12-05T00:00:00Z')",
            (synth_reports,),
        )
        conn.execute(
            "INSERT INTO decisions(symbol,score,action,reports,created_at) VALUES ('TCS',71,'BUY',?,'2026-12-05T00:01:00Z')",
            (legacy_agent_reports,),
        )
        conn.execute(
            "INSERT INTO decisions(symbol,score,action,reports,created_at) VALUES ('SBIN',55,'HOLD',?,'2026-12-05T00:02:00Z')",
            (legacy_research_reports,),
        )
        conn.execute(
            "INSERT INTO decisions(symbol,score,action,reports,created_at) VALUES ('TCS',31,'HOLD',?,'2026-12-05T00:03:00Z')",
            (real_reports,),
        )

    assert is_legacy_synthetic_decision({"reports": synth_reports}) is True
    assert is_legacy_synthetic_decision({"reports": legacy_agent_reports}) is True
    assert is_legacy_synthetic_decision({"reports": legacy_research_reports}) is True
    assert is_legacy_synthetic_decision({"reports": real_reports}) is False

    app = FastAPI()
    app.include_router(decision_router(lambda: store))
    client = TestClient(app, base_url="http://127.0.0.1")

    default_resp = client.get("/api/decision-centre/list")
    assert default_resp.status_code == 200
    assert default_resp.headers["X-Legacy-Excluded-Count"] == "3"
    assert [r["symbol"] for r in default_resp.json()] == ["TCS"]
    assert default_resp.json()[0]["action"] == "HOLD"

    all_resp = client.get("/api/decision-centre/list?include_legacy=true")
    assert all_resp.status_code == 200
    assert all_resp.headers["X-Legacy-Excluded-Count"] == "0"
    assert len(all_resp.json()) == 4


def test_archive_synthetic_decisions_dry_run_and_apply(tmp_path: Path):
    store = _make_store(tmp_path, "archive_test.db")
    db_path = Path(store.path)
    legacy_reports = json.dumps([
        {"agent": "News", "verdict": "HOLD", "rationale": "Neutral synthetic news baseline"},
        {"agent": "Quant", "verdict": "BUY", "rationale": "legacy"},
        {"agent": "Research", "verdict": "BUY", "rationale": "legacy"},
    ])
    real_reports = json.dumps([
        {"agent": "Fundamental Research", "verdict": "HOLD", "rationale": "modern"},
        {"agent": "Quantitative", "verdict": "HOLD", "rationale": "modern"},
    ])
    with store.connect() as conn:
        id_unreferenced = conn.execute(
            "INSERT INTO decisions(symbol,score,action,reports,created_at) VALUES ('INFY',73,'BUY',?,'2026-12-05T00:00:00Z')",
            (legacy_reports,),
        ).lastrowid
        id_referenced = conn.execute(
            "INSERT INTO decisions(symbol,score,action,reports,created_at) VALUES ('ICICIBANK',74,'BUY',?,'2026-12-05T00:01:00Z')",
            (legacy_reports,),
        ).lastrowid
        id_real = conn.execute(
            "INSERT INTO decisions(symbol,score,action,reports,created_at) VALUES ('TCS',31,'HOLD',?,'2026-12-05T00:02:00Z')",
            (real_reports,),
        ).lastrowid
        conn.execute(
            "INSERT INTO trading_sessions(id, trading_day, state, started, ends, market_close, settings, opening) "
            "VALUES ('sess-a7', '2026-12-05', 'ENDED', 1, 2, 3, '{}', '{}')",
        )
        conn.execute(
            "INSERT INTO research_tasks(id, session_id, agent, symbol, type, priority, created, expires, attempts, "
            "state, evidence_version, payload, idempotency_key, available_at) "
            "VALUES ('cand-1', 'sess-a7', 'Main Brain', 'ICICIBANK', 'CANDIDATE', 1, 1, 2, 0, 'COMPLETED', 'v1', '{}', 'idem-a7', 1)",
        )
        conn.execute(
            "INSERT INTO opportunity_records(id, session_id, symbol, discovered, market_at, evidence_at, expires, "
            "strategy, state, reason, rating, evidence_links) "
            "VALUES ('cand-1', 'sess-a7', 'ICICIBANK', 1, 1, 1, 2, 'intraday', 'OPEN', 'test', 74.0, '[]')",
        )
        conn.execute(
            "INSERT INTO research_decisions(candidate, decision_id) VALUES ('cand-1', ?)",
            (id_referenced,),
        )

    before_bytes = db_path.read_bytes()
    dry = run_archive(db_path, apply=False)
    assert dry["mode"] == "dry-run"
    assert dry["matched_count"] == 2
    assert dry["matched_ids"] == [id_unreferenced, id_referenced]
    assert dry["referenced_ids"] == [id_referenced]
    assert db_path.read_bytes() == before_bytes
    assert list(tmp_path.glob("archive_test.backup-*.db")) == []

    applied = run_archive(db_path, apply=True)
    assert applied["mode"] == "apply"
    backup_path = Path(applied["backup"])
    assert backup_path.is_file()
    assert backup_path.parent == db_path.parent
    assert applied["archived_ids"] == [id_unreferenced, id_referenced]
    assert applied["deleted_ids"] == [id_unreferenced]
    assert applied["skipped_referenced_ids"] == [id_referenced]

    with closing(sqlite3.connect(db_path)) as conn:
        remaining = {r[0] for r in conn.execute("SELECT id FROM decisions").fetchall()}
        archived = {r[0] for r in conn.execute("SELECT id FROM decisions_legacy_archive").fetchall()}
    assert remaining == {id_referenced, id_real}
    assert archived == {id_unreferenced, id_referenced}


def test_put_investment_settings_writes_audit_log(tmp_path: Path):
    store = _make_store(tmp_path)
    app = FastAPI()
    app.include_router(investment_router(market=None, current_store=lambda: store))
    client = TestClient(app, base_url="http://127.0.0.1")

    resp = client.put(
        "/api/investment/settings",
        json={"enabled": False, "refresh_minutes": 60, "stage_pages": 3},
    )
    assert resp.status_code == 200
    assert resp.json()["settings"] == {"enabled": False, "refresh_minutes": 60, "stage_pages": 3}

    with store.connect() as conn:
        rows = conn.execute(
            "SELECT event, actor, detail FROM audit_log WHERE event='investment_settings_updated'"
        ).fetchall()
    assert len(rows) == 1
    assert rows[0]["actor"] == "user"
    detail = json.loads(rows[0]["detail"])
    assert detail == {"enabled": False, "refresh_minutes": 60, "stage_pages": 3}
