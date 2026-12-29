"""Unit tests for P3 Critic (post-trade & post-signal review)."""

from __future__ import annotations

import json
import time

import pytest

from backend import core
from backend.learning.critic import (
    CriticHypothesis,
    CriticLLMResponse,
    critic_from_candidate_outcomes,
    get_activity_journal,
    parse_critic_hypotheses,
    review_closed_paper_trade,
    review_shadow_candidate,
)
from backend.learning.schema import ensure_learning_schema
from backend.outcome_labeler import ensure_schema as ensure_outcome_schema


def _make_store(tmp_path) -> core.Store:
    store = core.Store(str(tmp_path / "test_critic.db"))
    store.init()
    with store.connect() as conn:
        ensure_learning_schema(conn)
        ensure_outcome_schema(conn)
    return store


def test_parse_critic_hypotheses_valid():
    raw = json.dumps(
        {
            "abstain": False,
            "hypotheses": [
                {
                    "hypothesis": "Entry may have occurred near intraday exhaustion.",
                    "evidence_ids": ["ev-1", "ev-2"],
                    "confidence": 0.65,
                }
            ],
        }
    )
    result = parse_critic_hypotheses(raw, {"ev-1", "ev-2", "ev-3"})
    assert len(result) == 1
    assert result[0]["hypothesis"] == "Entry may have occurred near intraday exhaustion."
    assert result[0]["evidence_ids"] == ["ev-1", "ev-2"]
    assert result[0]["confidence"] == 0.65


def test_parse_critic_hypotheses_malformed_json_fails_closed():
    assert parse_critic_hypotheses("{not valid json", {"ev-1"}) == []
    assert parse_critic_hypotheses("", {"ev-1"}) == []
    assert parse_critic_hypotheses(None, {"ev-1"}) == []
    assert parse_critic_hypotheses("[]", {"ev-1"}) == []


def test_parse_critic_hypotheses_schema_error_fails_closed():
    # Extra forbidden field
    raw_extra = json.dumps(
        {
            "abstain": False,
            "unexpected": True,
            "hypotheses": [],
        }
    )
    assert parse_critic_hypotheses(raw_extra, {"ev-1"}) == []

    # Confidence out of bounds
    raw_bad_conf = json.dumps(
        {
            "abstain": False,
            "hypotheses": [
                {
                    "hypothesis": "Might be late momentum.",
                    "evidence_ids": ["ev-1"],
                    "confidence": 1.5,
                }
            ],
        }
    )
    assert parse_critic_hypotheses(raw_bad_conf, {"ev-1"}) == []

    # Verify Pydantic models reject extra fields directly
    with pytest.raises(Exception):
        CriticHypothesis(
            hypothesis="Valid hypothesis text",
            evidence_ids=["ev-1"],
            confidence=0.5,
            extra_field="nope",
        )
    with pytest.raises(Exception):
        CriticLLMResponse(abstain=False, hypotheses=[], extra="nope")


def test_parse_critic_hypotheses_abstention_returns_empty():
    raw = json.dumps(
        {
            "abstain": True,
            "hypotheses": [
                {
                    "hypothesis": "Possible spread widening at close.",
                    "evidence_ids": ["ev-1"],
                    "confidence": 0.4,
                }
            ],
        }
    )
    assert parse_critic_hypotheses(raw, {"ev-1"}) == []


def test_parse_critic_hypotheses_unknown_evidence_ids_rejected():
    raw = json.dumps(
        {
            "abstain": False,
            "hypotheses": [
                {
                    "hypothesis": "Possible volume fade after breakout.",
                    "evidence_ids": ["ev-1", "ev-unknown"],
                    "confidence": 0.55,
                }
            ],
        }
    )
    assert parse_critic_hypotheses(raw, {"ev-1"}) == []


def test_review_closed_paper_trade_math_upsert_and_audit(tmp_path):
    store = _make_store(tmp_path)
    llm_raw = json.dumps(
        {
            "abstain": False,
            "hypotheses": [
                {
                    "hypothesis": "Slippage may have increased during opening volatility.",
                    "evidence_ids": ["fill-101"],
                    "confidence": 0.7,
                }
            ],
        }
    )
    review = review_closed_paper_trade(
        store,
        order_id=101,
        symbol="TCS",
        horizon="swing",
        net_pnl_paise=4500,
        net_risk_paise=2000,
        decision_id=7,
        mfe_pct=2.4,
        mae_pct=-0.6,
        hold_seconds=3600,
        exit_reason="TARGET",
        regime="TRENDING_UP",
        modeled_slippage_bps=5.0,
        realized_slippage_bps=7.25,
        evidence_hash="abc123",
        llm_raw_response=llm_raw,
        valid_evidence_ids={"fill-101"},
    )
    assert review["ref_type"] == "PAPER_TRADE"
    assert review["ref_id"] == "101"
    assert review["symbol"] == "TCS"
    assert review["net_r"] == 2.25
    assert review["slippage_delta_bps"] == 2.25
    assert len(review["hypotheses"]) == 1
    assert review["data_source"] == "PAPER"

    # Upsert same order_id updates cleanly rather than duplicating
    updated = review_closed_paper_trade(
        store,
        order_id=101,
        symbol="TCS",
        horizon="swing",
        net_pnl_paise=-1000,
        net_risk_paise=2000,
        modeled_slippage_bps=5.0,
        realized_slippage_bps=6.125,
    )
    assert updated["net_r"] == -0.5
    assert updated["slippage_delta_bps"] == 1.125

    with store.connect() as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM learning_critic_reviews WHERE ref_type='PAPER_TRADE'"
        ).fetchone()[0]
        assert count == 1
        events = conn.execute(
            "SELECT event FROM audit_log WHERE event='learning_critic_recorded'"
        ).fetchall()
        assert len(events) == 2


def test_review_closed_paper_trade_zero_risk_gives_none_net_r(tmp_path):
    store = _make_store(tmp_path)
    review = review_closed_paper_trade(
        store,
        order_id=102,
        symbol="INFY",
        horizon="intraday",
        net_pnl_paise=1000,
        net_risk_paise=0,
    )
    assert review["net_r"] is None
    assert review["slippage_delta_bps"] is None


def test_review_shadow_candidate(tmp_path):
    store = _make_store(tmp_path)
    review = review_shadow_candidate(
        store,
        candidate_id="cand-99",
        symbol="RELIANCE",
        horizon="swing",
        decision_id=12,
        net_r=1.4,
        mfe_pct=3.1,
        mae_pct=-0.8,
        hold_seconds=86400,
        exit_reason="EOD",
        regime="RANGE",
        evidence_hash="hash99",
    )
    assert review["ref_type"] == "SHADOW_CANDIDATE"
    assert review["ref_id"] == "cand-99"
    assert review["data_source"] == "SHADOW"
    assert review["net_r"] == 1.4
    assert review["net_pnl_paise"] is None


@pytest.mark.parametrize(
    ("data_source", "symbol"),
    [
        ("SYNTHETIC", "TCS"),
        ("FIXTURE", "INFY"),
        ("LEGACY", "HDFCBANK"),
        ("BACKTEST", "SBIN"),
        ("PAPER", "SIMULATED_TEST_1"),
        ("SHADOW", "MOCK_STOCK"),
    ],
)
def test_provenance_rejects_ineligible_sources(tmp_path, data_source, symbol):
    store = _make_store(tmp_path)
    with pytest.raises(ValueError):
        review_closed_paper_trade(
            store,
            order_id=200,
            symbol=symbol,
            horizon="swing",
            net_pnl_paise=100,
            net_risk_paise=100,
            data_source=data_source,
        )
    with pytest.raises(ValueError):
        review_shadow_candidate(
            store,
            candidate_id="cand-bad",
            symbol=symbol,
            horizon="swing",
            data_source=data_source,
        )


def test_get_activity_journal_separates_paper_and_shadow(tmp_path):
    store = _make_store(tmp_path)
    review_closed_paper_trade(
        store,
        order_id=1,
        symbol="TCS",
        horizon="swing",
        net_pnl_paise=2000,
        net_risk_paise=1000,
        modeled_slippage_bps=4.0,
        realized_slippage_bps=6.0,
    )
    review_closed_paper_trade(
        store,
        order_id=2,
        symbol="INFY",
        horizon="swing",
        net_pnl_paise=-500,
        net_risk_paise=1000,
        modeled_slippage_bps=4.0,
        realized_slippage_bps=5.0,
    )
    review_shadow_candidate(
        store,
        candidate_id="sh-1",
        symbol="TCS",
        horizon="swing",
        net_r=3.0,
    )

    with store.connect() as conn:
        journal = get_activity_journal(conn)
        assert len(journal["paper_trades"]) == 2
        assert len(journal["shadow_candidates"]) == 1
        assert journal["summary"]["PAPER"] == {
            "count": 2,
            "avg_net_r": 0.75,
            "avg_slippage_delta_bps": 1.5,
        }
        assert journal["summary"]["SHADOW"] == {
            "count": 1,
            "avg_net_r": 3.0,
            "avg_slippage_delta_bps": None,
        }

        # Filtering by symbol keeps separation intact
        tcs_only = get_activity_journal(conn, symbol="tcs")
        assert len(tcs_only["paper_trades"]) == 1
        assert len(tcs_only["shadow_candidates"]) == 1

        # Filtering by data_source isolates that bucket
        shadow_only = get_activity_journal(conn, data_source="SHADOW")
        assert shadow_only["paper_trades"] == []
        assert len(shadow_only["shadow_candidates"]) == 1


def test_critic_from_candidate_outcomes_skips_ineligible_and_is_idempotent(tmp_path):
    store = _make_store(tmp_path)
    now = int(time.time())
    with store.connect() as conn:
        rows = [
            # Eligible PAPER with order_id and net_pnl_paise
            ("TCS", "cand-p1", "PAPER", "swing", 501, 10, 3000, 1500, 2.0, 2.5, -0.5, now),
            # Eligible SHADOW
            ("INFY", "cand-s1", "SHADOW", "swing", None, 11, None, None, 1.2, 1.8, -0.4, now),
            # Ineligible synthetic/fixture/legacy rows
            ("HDFCBANK", "cand-syn", "SYNTHETIC", "swing", None, None, None, None, 5.0, 5.0, 0.0, now),
            ("SBIN", "cand-fix", "FIXTURE", "swing", None, None, None, None, 1.0, 1.0, 0.0, now),
            ("ITC", "cand-leg", "LEGACY", "swing", None, None, None, None, 0.5, 0.5, 0.0, now),
            ("SIMULATED_TEST_9", "cand-sym", "SHADOW", "swing", None, None, None, None, 0.2, 0.2, 0.0, now),
        ]
        conn.executemany(
            """INSERT INTO candidate_outcomes (
                symbol, candidate_id, data_source, horizon, order_id, decision_id,
                net_pnl_paise, net_risk_paise, r_multiple, mfe_pct, mae_pct, labeled_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            rows,
        )

    first = critic_from_candidate_outcomes(store)
    assert first == {"created": 2, "skipped_ineligible": 4, "total_reviewed": 2}

    second = critic_from_candidate_outcomes(store)
    assert second == {"created": 0, "skipped_ineligible": 4, "total_reviewed": 2}

    with store.connect() as conn:
        journal = get_activity_journal(conn)
        assert [r["ref_id"] for r in journal["paper_trades"]] == ["501"]
        assert journal["paper_trades"][0]["net_r"] == 2.0
        assert [r["ref_id"] for r in journal["shadow_candidates"]] == ["cand-s1"]
        assert journal["shadow_candidates"][0]["net_r"] == 1.2
