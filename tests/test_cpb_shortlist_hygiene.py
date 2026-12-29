"""Tests for PIT snapshots (Item 9) and shortlist hygiene (Item 11)."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace

from backend import intelligence_sources as isrc
from backend import investor_gate
from backend import pit_snapshots
from backend import shortlist_brain as brain
from backend import shortlist_detail as detail
from backend import shortlist_features as sf
from backend import shortlist_pipeline as sp
from backend import shortlist_store as sstore
from backend import shortlist_triggers as trig
from backend.core import Store
from backend.shortlist_config import ShortlistSettings
from backend.shortlist_recovery import ensure_schema
from backend.shortlist_types import Candidate


def test_pit_snapshots_append_only_and_dedupe():
    conn = sqlite3.connect(":memory:")
    pit_snapshots.ensure_schema(conn)

    # First insert appends.
    id1 = pit_snapshots.record_snapshot(
        conn,
        "shortlist_published",
        "BSE:ACEVECTOR",
        {"b": 2, "a": 1},
        horizon="swing",
        observed_at=1000,
        dedupe_key="published:swing:ACEVECTOR",
    )
    assert id1 is not None

    # Same canonical payload (different key order) with same dedupe_key is skipped.
    id_dup = pit_snapshots.record_snapshot(
        conn,
        "shortlist_published",
        "acevector",
        {"a": 1, "b": 2},
        horizon="swing",
        observed_at=1005,
        dedupe_key="published:swing:ACEVECTOR",
    )
    assert id_dup is None

    # Different payload appends a new row (append-only).
    id2 = pit_snapshots.record_snapshot(
        conn,
        "shortlist_published",
        "NSE:ACEVECTOR",
        {"a": 1, "b": 3},
        horizon="swing",
        observed_at=1010,
        dedupe_key="published:swing:ACEVECTOR",
    )
    assert id2 is not None and id2 > id1

    # NULL horizon dedupe matches properly.
    id3 = pit_snapshots.record_snapshot(
        conn,
        "shortlist_features",
        "BSE:XYZ",
        {"close": 100.0},
        horizon=None,
        observed_at=1015,
        dedupe_key="features:BSE_EQ|1:h1",
    )
    id3_dup = pit_snapshots.record_snapshot(
        conn,
        "shortlist_features",
        "XYZ",
        {"close": 100.0},
        horizon=None,
        observed_at=1020,
        dedupe_key="features:BSE_EQ|1:h1",
    )
    assert id3 is not None and id3_dup is None

    rows = conn.execute("SELECT kind, symbol, horizon FROM pit_snapshots ORDER BY id").fetchall()
    assert rows == [
        ("shortlist_published", "ACEVECTOR", "swing"),
        ("shortlist_published", "ACEVECTOR", "swing"),
        ("shortlist_features", "XYZ", None),
    ]


def test_normalize_symbol_matches_exchange_prefixes():
    assert pit_snapshots.normalize_symbol("BSE:XYZ") == "XYZ"
    assert pit_snapshots.normalize_symbol("NSE:XYZ") == "XYZ"
    assert pit_snapshots.normalize_symbol("  bse: acevector ") == "ACEVECTOR"
    assert pit_snapshots.normalize_symbol("XYZ") == "XYZ"
    assert pit_snapshots.normalize_symbol(None) == ""


def test_shortlist_store_publish_writes_deduped_pit_snapshot(tmp_path):
    store = Store(str(tmp_path / "test.db"))
    with store.connect() as conn:
        sstore.init(conn)
        row = {
            "horizon": "swing",
            "symbol": "BSE:XYZ",
            "instrument_key": "BSE_EQ|INE000A01001",
            "rank": 1,
            "score": 82.5,
            "status": "MONITOR",
            "freshness": "FRESH",
            "reasons": ["r1"],
            "research": None,
            "cycle_id": "c1",
        }
        sstore.publish(conn, [row], now=1000)
        sstore.publish(conn, [row], now=1005)
        assert len(sstore.published(conn, "swing")["rows"]) == 1
        snap_count = conn.execute(
            "SELECT COUNT(*) FROM pit_snapshots WHERE kind='shortlist_published' AND symbol='XYZ'"
        ).fetchone()[0]
        assert snap_count == 1

        # Changed score appends a second snapshot.
        sstore.publish(conn, [{**row, "score": 85.0}], now=1010)
        snap_count2 = conn.execute(
            "SELECT COUNT(*) FROM pit_snapshots WHERE kind='shortlist_published' AND symbol='XYZ'"
        ).fetchone()[0]
        assert snap_count2 == 2

        # unpublish matches normalized symbol as well.
        removed = sstore.unpublish(conn, "swing", ["XYZ"])
        assert removed == 1
        assert sstore.published(conn, "swing")["rows"] == []


def test_trigger_sweep_and_handle_exit_new_state():
    conn = sqlite3.connect(":memory:")
    trig.init(conn)

    now = int(datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc).timestamp())
    old_ts = now - 2 * 86400
    fresh_ts = now - 60

    trig.record(
        conn,
        [trig.Trigger("k_old", "material_news", "OLDCO", None, None, "news:1", 70, {})],
        now=old_ts,
    )
    trig.record(
        conn,
        [trig.Trigger("k_live", "material_news", "BSE:XYZ", None, None, "news:2", 75, {})],
        now=fresh_ts,
    )

    expired = sp.sweep_triggers(conn, now=now, ttl_s=86400)
    assert expired == 1
    old_row = conn.execute("SELECT state, handled_at, outcome FROM shortlist_triggers WHERE key='k_old'").fetchone()
    assert old_row[0] == "SUPPRESSED"
    assert old_row[1] == now
    assert json.loads(old_row[2])["status"] == "EXPIRED"

    # Fresh trigger for BSE:XYZ is still NEW until handled using bare symbol XYZ.
    assert len(trig.pending(conn)) == 1
    handled = sp.handle_symbol_triggers(conn, "XYZ", now=now, outcome={"status": "HANDLED", "horizon": "swing"})
    assert handled == 1
    live_row = conn.execute("SELECT state, handled_at, outcome FROM shortlist_triggers WHERE key='k_live'").fetchone()
    assert live_row[0] == "DONE"
    assert live_row[1] == now
    assert json.loads(live_row[2])["status"] == "HANDLED"
    assert trig.pending(conn) == []


def test_consolidate_filters_none_from_gate_verdict_ids(tmp_path):
    store = Store(str(tmp_path / "gate.db"))
    now = 1_767_000_000
    with store.connect() as conn:
        ensure_schema(conn)
        conn.execute(
            """CREATE TABLE IF NOT EXISTS investor_gate_verdicts (
               id INTEGER PRIMARY KEY, symbol TEXT NOT NULL, issuer TEXT,
               verdict TEXT NOT NULL, data_state TEXT NOT NULL, threshold_days INTEGER NOT NULL,
               reporting_period_end TEXT, publication_at TEXT, source_retrieved_at TEXT,
               reasons TEXT NOT NULL, flags TEXT NOT NULL, warnings TEXT NOT NULL DEFAULT '[]',
               original_reviews TEXT NOT NULL, forced TEXT, candidate_id TEXT, research_id TEXT,
               evaluated_at INTEGER NOT NULL, expires_at INTEGER NOT NULL)"""
        )

    pipe = sp.ShortlistPipeline(market=None, research_service=None)
    pipe._sources = detail.EvidenceSources(
        analysis=lambda _isin: {
            "earnings_view": {"data_state": "FRESH", "age_days": 10, "reporting_period_end": "2026-12-19"},
            "red_flags": [],
        },
        stale_after_days=135,
    )
    pipe.news_block = lambda _s, _i: None
    ctx = sp._Cycle(
        id="c1",
        window="market",
        work=frozenset(),
        estop=False,
        settings=ShortlistSettings(),
        now=now,
        reference={},
    )
    cand = Candidate("swing", "NSE_EQ|INE000A01001", "ACEVECTOR", "INE000A01001", 80.0, {}, None)
    feats = sf.FeatureRow(
        "NSE_EQ|INE000A01001", "ACEVECTOR", "2026-12-28", 252, "CANDLE_CACHE", {"close": 100.0}, None, "hash1"
    )
    dossier = detail.build_dossier(
        cand, feats, quote=None, sources=pipe._sources, settings=ctx.settings, now=now, policy_digest="p1"
    )

    # _maybe_reeval_gate_hint injects {"id": None, "verdict": "PASS", ...} when no stored verdict exists.
    pipe._consolidate(store, ctx, cand, dossier, None, 100.0, 0)

    with store.connect() as conn:
        ev_raw = conn.execute(
            "SELECT evidence FROM shortlist_outcomes WHERE symbol='ACEVECTOR' AND horizon='swing'"
        ).fetchone()[0]
    ev = json.loads(ev_raw)
    assert None not in ev["gate_verdict_ids"]
    assert ev["gate_verdict_ids"] == []


def test_decide_records_dossier_snapshot_and_handles_triggers(tmp_path):
    store = Store(str(tmp_path / "decide.db"))
    now = 1_767_000_000
    with store.connect() as conn:
        ensure_schema(conn)
        trig.record(
            conn,
            [trig.Trigger("k_dec", "material_news", "BSE:XYZ", None, None, "news:99", 70, {})],
            now=now - 30,
        )

    pipe = sp.ShortlistPipeline(market=None, research_service=None)
    pipe._sources = detail.EvidenceSources()
    pipe.news_block = lambda _s, _i: None
    ctx = sp._Cycle(
        id="c1",
        window="market",
        work=frozenset(),
        estop=False,
        settings=ShortlistSettings(),
        now=now,
        reference={},
    )
    cand = Candidate("swing", "BSE_EQ|INE000A01002", "BSE:XYZ", "INE000A01002", 75.0, {}, None)
    feats = sf.FeatureRow(
        "BSE_EQ|INE000A01002", "BSE:XYZ", "2026-12-28", 252, "CANDLE_CACHE", {"close": 50.0}, None, "hash2"
    )
    dossier = detail.build_dossier(
        cand, feats, quote=None, sources=pipe._sources, settings=ctx.settings, now=now, policy_digest="p1"
    )

    pipe._decide(store, ctx, cand, dossier, feats)
    pipe._decide(store, ctx, cand, dossier, feats)  # second write dedupes

    with store.connect() as conn:
        cnt = conn.execute(
            "SELECT COUNT(*) FROM pit_snapshots WHERE kind='shortlist_dossier' AND symbol='XYZ'"
        ).fetchone()[0]
        state = conn.execute("SELECT state FROM shortlist_triggers WHERE key='k_dec'").fetchone()[0]
    assert cnt == 1
    assert state == "DONE"


def test_investor_gate_publication_at_propagation():
    conn = sqlite3.connect(":memory:")
    conn.executescript(investor_gate.SCHEMA)

    # Supplied via published_at fallback key.
    res = investor_gate.evaluate_gate(
        {
            "earnings_view": {
                "data_state": "FRESH",
                "age_days": 5,
                "reporting_period_end": "2026-12-20",
                "published_at": "2026-12-22T09:00:00Z",
            },
            "red_flags": [],
        },
        None,
        set(),
    )
    assert res["publication_at"] == "2026-12-22T09:00:00Z"

    vid = investor_gate.record_verdict(
        conn,
        symbol="INFY",
        issuer="INE009A01021",
        result=res,
        original_reviews={},
        forced=None,
        threshold_days=135,
        now=1_767_000_000,
    )
    stored = conn.execute("SELECT publication_at FROM investor_gate_verdicts WHERE id=?", (vid,)).fetchone()[0]
    assert stored == "2026-12-22T09:00:00Z"

    # Nullable when omitted upstream.
    res_none = investor_gate.evaluate_gate(
        {"earnings_view": {"data_state": "FRESH", "age_days": 5, "reporting_period_end": "2026-12-20"}, "red_flags": []},
        None,
        set(),
    )
    assert res_none["publication_at"] is None


def test_intelligence_sources_effective_at_propagation():
    now = 1_767_000_000

    # action_items falls back to ex-date when expiry_date is missing.
    actions = list(
        isrc.action_items(
            [
                {
                    "name": "Dividend",
                    "event_details": [
                        {"name": "Announcement Date", "value": "20 Dec 2026"},
                        {"name": "Ex-Date", "value": "28 Dec 2026"},
                    ],
                }
            ],
            "INFY",
            "INE009A01021",
            now=now,
        )
    )
    assert len(actions) == 1
    assert actions[0].effective_at is not None and actions[0].effective_at > actions[0].published_at

    # sec_items populates effective_at from filingDate.
    sec_payload = {
        "cik": "0001067491",
        "filings": {
            "recent": {
                "form": ["6-K"],
                "accessionNumber": ["0001067491-26-000001"],
                "acceptanceDateTime": ["2026-12-20T14:30:00Z"],
                "filingDate": ["2026-12-20"],
            }
        },
    }
    sec = list(isrc.sec_items(sec_payload, "INFY"))
    assert len(sec) == 1
    assert sec[0].effective_at is not None

    # news_items populates effective_at when supplied, None when omitted.
    watch = {"INFY": {"instrument_key": "NSE_EQ|INE009A01021"}}
    news = list(
        isrc.news_items(
            {
                "NSE_EQ|INE009A01021": [
                    {
                        "heading": "Infosys wins contract award",
                        "article_link": "https://example.com/1",
                        "published_time": (now - 100) * 1000,
                        "effective_time": (now - 50) * 1000,
                    },
                    {
                        "heading": "Infosys routine update",
                        "article_link": "https://example.com/2",
                        "published_time": (now - 100) * 1000,
                    },
                ]
            },
            watch,
            now=now,
        )
    )
    assert news[0].effective_at == now - 50
    assert news[1].effective_at is None

    # fundamental_items populates effective_at when filing_date is supplied.
    settings = SimpleNamespace(ownership_delta_pp=1.0, distress_drop_pct=20.0)
    fund = list(
        isrc.fundamental_items(
            {
                "income_statement": [
                    {
                        "category": "net_profit",
                        "history": [
                            {"period": "Sep 2026", "value": 100, "filing_date": "2026-10-15"},
                            {"period": "Jun 2026", "value": 95},
                        ],
                    }
                ]
            },
            "INFY",
            "INE009A01021",
            settings,
            "income-statement",
        )
    )
    assert len(fund) == 1
    assert fund[0].effective_at is not None


def test_shortlist_brain_consolidate_excludes_none_gate_verdict_ids():
    now = 1_767_000_000
    dossier = SimpleNamespace(
        symbol="ACEVECTOR",
        horizon="swing",
        fingerprint="fp1",
        passes=True,
        status="READY",
        blockers=[],
    )
    gates = brain.GateReads(
        verdicts=[
            {"id": None, "symbol": "ACEVECTOR", "verdict": "PASS", "expires_at": now + 3600},
            {"id": 42, "symbol": "ACEVECTOR", "verdict": "PASS", "expires_at": now + 3600},
        ],
        news_block=None,
        news_checked=True,
        intel_hold=False,
        session=None,
        entry_cutoff=None,
        emergency_stop=False,
        paper_mode=True,
        authorized=frozenset(),
    )
    outcome = brain.consolidate(dossier, research=None, gates=gates, freshness="FRESH", now=now)
    assert outcome.evidence["gate_verdict_ids"] == [42]
