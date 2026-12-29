"""Tests for ML logging, content-addressed evidence blobs, PIT snapshots, and decision_id wiring in backend/engine.py."""

from __future__ import annotations

import asyncio
import gzip
from hashlib import sha256
import json
from pathlib import Path
from time import time
from unittest.mock import AsyncMock, MagicMock, patch

from backend.core import Store
from backend.engine import (
    CriticalReview,
    Engine,
    EngineConfig,
    ROLES,
    Review,
    _append_dropped_candidates_jsonl,
    _write_evidence_blob,
)
from backend.lifecycle import day_key


def _make_dropped_records(count: int, ts: int = 1798434000) -> list[dict]:
    return [
        {
            "ts": ts,
            "session_id": "sess-ml-1",
            "symbol": f"SYM{i:02d}",
            "score": 80 + (i % 5),
            "floor": 85,
            "base_floor": 80,
            "spread_bps": 8 + (i % 6),
            "market_regime": "BROAD_DECLINE",
            "drop_reason": "BROAD_DECLINE_FLOOR",
        }
        for i in range(count)
    ]


def test_append_dropped_candidates_jsonl_writes_all_rows_without_truncation(tmp_path):
    store = Store(tmp_path / "ml.sqlite")
    ts = 1798434000
    records = _make_dropped_records(25, ts=ts)
    _append_dropped_candidates_jsonl(store, records)

    expected_day = day_key(ts).replace("-", "")
    log_path = tmp_path / "ml-logs" / f"dropped-candidates-{expected_day}.jsonl"
    assert log_path.exists()

    lines = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 25
    assert [r["symbol"] for r in lines] == [f"SYM{i:02d}" for i in range(25)]
    required_keys = {"ts", "session_id", "symbol", "score", "floor", "base_floor", "spread_bps", "market_regime", "drop_reason"}
    for row in lines:
        assert required_keys.issubset(row.keys())
        assert row["drop_reason"] == "BROAD_DECLINE_FLOOR"

    # Second call appends rather than overwriting
    _append_dropped_candidates_jsonl(store, _make_dropped_records(2, ts=ts))
    lines_after = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines_after) == 27

    # Non-fatal on invalid store path
    class BadStore:
        path = tmp_path / "not_a_dir" / ("\x00bad.db")

    _append_dropped_candidates_jsonl(BadStore(), records[:1])


def test_write_evidence_blob_content_addressed_and_atomic(tmp_path):
    store = Store(tmp_path / "blob.sqlite")
    payload = {
        "prompt_version": 1,
        "strategy": "verified-momentum",
        "inputs": {"market": {"price": 100.5, "bars": [1, 2, 3]}},
        "provider": "openai",
        "models": {},
        "providers": {},
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    version = sha256(canonical).hexdigest()

    blob_path = _write_evidence_blob(store, version, payload)
    expected_path = tmp_path / "evidence" / version[:2] / f"{version}.json.gz"
    assert blob_path == expected_path
    assert expected_path.exists()

    # No leftover temp files
    assert list(expected_path.parent.glob("*.tmp")) == []

    # Decompressed canonical JSON hashes identically to version
    raw = gzip.decompress(expected_path.read_bytes())
    assert sha256(raw).hexdigest() == version
    assert json.loads(raw.decode("utf-8")) == payload

    # Second write is an idempotent no-op
    mtime_before = expected_path.stat().st_mtime_ns
    assert _write_evidence_blob(store, version, payload) == expected_path
    assert expected_path.stat().st_mtime_ns == mtime_before


def test_evaluate_writes_evidence_blob_pit_snapshot_and_decision_id(tmp_path):
    store = Store(tmp_path / "engine_ml.sqlite")
    now = int(time())
    session_id = "sess-eval-1"
    cand_id = "cand-eval-1"
    symbol = "INFY"
    bars = [
        {"open": 100.0 + i * 0.2, "high": 101.0 + i * 0.2, "low": 99.8 + i * 0.2, "close": 100.5 + i * 0.3, "volume": 10000}
        for i in range(10)
    ]

    with store.connect() as conn:
        conn.execute(
            "INSERT INTO trading_sessions(id,trading_day,state,started,ends,market_close,settings,opening) VALUES(?,?,?,?,?,?,?,?)",
            (session_id, day_key(now), "ACTIVE", now - 60, now + 3600, now + 7200, json.dumps({"mode": "paper"}), "{}"),
        )
        conn.execute(
            """INSERT INTO research_tasks(
                id,session_id,agent,symbol,type,priority,created,expires,state,
                evidence_version,payload,idempotency_key,available_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (cand_id, session_id, "Main Brain", symbol, "research", 10, now, now + 600, "running", "v1", "{}", "idem-eval-1", now),
        )
        conn.execute(
            """INSERT INTO opportunity_records(
                id,session_id,symbol,discovered,expires,reference_paise,strategy,state,rating
            ) VALUES(?,?,?,?,?,?,?,?,?)""",
            (cand_id, session_id, symbol, now, now + 600, 10300, "intraday", "RESEARCHING", 88.0),
        )
        # Ensure paid_ai_usage_inr exists with decision_id column
        conn.execute(
            """CREATE TABLE IF NOT EXISTS paid_ai_usage_inr(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                decision_id INTEGER
            )"""
        )
        usage_id = conn.execute("INSERT INTO paid_ai_usage_inr(decision_id) VALUES (NULL)").lastrowid
        # Ensure pit_snapshots exists (compatible with backend.pit_snapshots)
        conn.execute(
            """CREATE TABLE IF NOT EXISTS pit_snapshots(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL,
                symbol TEXT NOT NULL,
                horizon TEXT,
                session_id TEXT,
                decision_id INTEGER,
                observed_at INTEGER NOT NULL,
                session_date TEXT,
                payload_hash TEXT,
                dedupe_key TEXT,
                payload TEXT NOT NULL
            )"""
        )

    market = MagicMock()
    market.connection = "CONNECTED"
    market.lock = MagicMock()
    market.catalog = {symbol: {"tick_size": 0.05}}
    market.quote_snapshot.return_value = (
        {
            symbol: {
                "price": 103.0,
                "source": "LIVE",
                "trade_time": now,
                "fetched_at": now,
            }
        },
        now,
    )
    market.fee_instrument.return_value = {"exchange": "NSE", "segment": "NSE_EQ"}

    providers = MagicMock()
    providers.key_count.return_value = 1
    providers.main_agent_paid_complete = AsyncMock(
        return_value=(
            "Consensus approved on clean trend.",
            {"model": "gemini-3.5-flash", "cost_inr": 0.05, "latency_ms": 120, "usage_id": usage_id},
        )
    )

    engine = Engine(market, providers, router=None, discovery=None)
    evidence_obj = {
        "issuer": "INFY",
        "evidence": {
            "market": {"bars": bars, "indicators": {"vwap": 101.2, "rvol": 1.8}},
            "news": {"articles": [], "headlines": {"items": []}},
            "fundamental": {"pe": 22.0},
        },
        "investor_analysis": {"red_flags": []},
    }

    async def fake_evidence(s, r):
        return evidence_obj

    async def fake_review(s, role, provider, ev, timeout, model=None, session_id=None, work=None, research_id=None):
        if role == "Critical Review":
            return (
                CriticalReview(
                    decision="APPROVE",
                    evidence=["market"],
                    rationale="No unresolved risks.",
                    limitations="Intraday only.",
                    objections=[],
                    objections_checked=["red_flags"],
                    unresolved_risks=[],
                ),
                50,
                None,
            )
        req_ev = "news" if role == "News" else ("fundamental" if role == "Fundamental Research" else "market")
        return (
            Review(
                decision="APPROVE",
                evidence=[req_ev],
                rationale="Strong setup.",
                limitations="Normal volatility.",
                objections=[],
            ),
            40,
            None,
        )

    engine.evidence = fake_evidence
    engine.review = fake_review

    fake_execute = MagicMock(return_value={"id": "ord-1"})
    config = EngineConfig(mode="paper", entries_paused=False, minimum_score=80)
    row = {
        "symbol": symbol,
        "momentum_score": 88.0,
        "price": 103.0,
        "spread": 0.0005,
        "strategy": "intraday",
        "market_regime": "TRENDING",
    }

    # Stub strategy_book plan as authorized and record_snapshot if module isn't created yet
    fake_plan = MagicMock(authorized=True, min_score=70, capital_rupees=50000, stop_pct=1.0, target_pct=2.0, min_reward_risk=1.5)
    fake_book = MagicMock(strategies={"intraday": fake_plan})

    with patch("backend.engine.execute", fake_execute), \
         patch("backend.engine.strategy_book.load", return_value=fake_book), \
         patch("backend.engine.gate_check", return_value=({"verdict": "PASS", "data_state": "FRESH", "reasons": [], "threshold_days": 120}, None)), \
         patch("backend.engine.gate_record"):
        # Run with real backend.pit_snapshots if present, otherwise inject a compatible stub
        try:
            import backend.pit_snapshots  # noqa: F401
            payload = asyncio.run(
                engine._evaluate_candidate_body(store, config, row, cand_id, allow_entry=True, session_id=session_id)
            )
        except ImportError:
            import sys
            import types

            stub = types.ModuleType("backend.pit_snapshots")

            def _stub_record(conn, kind, sym, pl, *, horizon=None, session_id=None, decision_id=None, observed_at=None, session_date=None, dedupe_key=None):
                raw = json.dumps(pl, sort_keys=True, separators=(",", ":"), default=str)
                h = sha256(raw.encode("utf-8")).hexdigest()
                return conn.execute(
                    """INSERT INTO pit_snapshots(kind,symbol,horizon,session_id,decision_id,observed_at,session_date,payload_hash,dedupe_key,payload)
                       VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (kind, sym, horizon, session_id, decision_id, observed_at or int(time()), session_date, h, dedupe_key, raw),
                ).lastrowid

            stub.record_snapshot = _stub_record
            with patch.dict(sys.modules, {"backend.pit_snapshots": stub}):
                payload = asyncio.run(
                    engine._evaluate_candidate_body(store, config, row, cand_id, allow_entry=True, session_id=session_id)
                )

    did = payload["id"]
    assert payload["action"] == "BUY"
    assert len(payload["reports"]) == len(ROLES)

    # 1. Autonomous BUY execute() received decision_id
    assert fake_execute.called
    assert fake_execute.call_args.kwargs.get("decision_id") == did

    with store.connect() as conn:
        # 2. paid_ai_usage_inr.decision_id updated
        paid_row = conn.execute("SELECT decision_id FROM paid_ai_usage_inr WHERE id=?", (usage_id,)).fetchone()
        assert paid_row[0] == did

        # 3. agent_memory evidence_version matches content-addressed .json.gz blob
        mem_row = conn.execute(
            "SELECT evidence_version FROM agent_memory WHERE decision_id=? AND agent='Main Brain'", (did,)
        ).fetchone()
        ev_ver = mem_row[0]
        blob = Path(store.path).parent / "evidence" / ev_ver[:2] / f"{ev_ver}.json.gz"
        assert blob.exists()
        assert sha256(gzip.decompress(blob.read_bytes())).hexdigest() == ev_ver

        # 4. pit_snapshots contains decision_market row linked to decision_id
        snap = conn.execute(
            "SELECT kind, symbol, horizon, session_id, decision_id, payload FROM pit_snapshots WHERE decision_id=?",
            (did,),
        ).fetchone()
        assert snap is not None
        assert snap[0] == "decision_market"
        assert snap[1] == symbol
        assert snap[2] == "intraday"
        assert snap[3] == session_id
        assert snap[4] == did
        snap_data = json.loads(snap[5])
        assert snap_data["evidence_version"] == ev_ver
        assert snap_data["score"] == 88.0
        assert snap_data["market_regime"] == "TRENDING"
        assert snap_data["indicators"]["vwap"] == 101.2
