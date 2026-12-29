"""Unit tests for P2 — Mistake Ledger & Deterministic Classifier."""

from __future__ import annotations

import json

import pytest

from backend import core
from backend.learning.mistakes import (
    MISTAKE_CLASSES,
    NON_LESSON_CLASSES,
    classify_deterministic,
    is_lesson_eligible,
    list_bugs,
    list_mistakes,
    mistake_counts_by_class,
    parse_llm_commentary,
    record_mistake,
)


def _make_store(tmp_path) -> core.Store:
    store = core.Store(str(tmp_path / "test_p2_mistakes.db"))
    store.init()
    return store


def test_constants():
    assert MISTAKE_CLASSES == (
        "SYSTEM_DEFECT",
        "DATA",
        "RULE",
        "THESIS",
        "EXECUTION",
        "REGIME",
        "BAD_LUCK",
    )
    assert NON_LESSON_CLASSES == frozenset({"BAD_LUCK", "SYSTEM_DEFECT"})


def test_classify_all_seven_classes_and_priority():
    cls, conf, ev = classify_deterministic(
        system_defect=True,
        data_issue=True,
        rule_failed_after_ai=True,
        slippage_delta_bps=50.0,
        regime_mismatch=True,
        thesis_invalidated=True,
    )
    assert cls == "SYSTEM_DEFECT"
    assert 0.0 < conf <= 1.0
    assert ev

    cls, _, _ = classify_deterministic(
        data_issue=True,
        rule_failed_after_ai=True,
        slippage_delta_bps=50.0,
        regime_mismatch=True,
        thesis_invalidated=True,
    )
    assert cls == "DATA"

    cls, _, _ = classify_deterministic(
        rule_failed_after_ai=True,
        slippage_delta_bps=50.0,
        regime_mismatch=True,
        thesis_invalidated=True,
    )
    assert cls == "RULE"

    cls, _, ev = classify_deterministic(
        slippage_delta_bps=25.0,
        slippage_tolerance_bps=15.0,
        regime_mismatch=True,
        thesis_invalidated=True,
    )
    assert cls == "EXECUTION"
    assert any("slippage_delta_bps" in item for item in ev)

    cls, _, _ = classify_deterministic(
        slippage_delta_bps=10.0,
        slippage_tolerance_bps=15.0,
        regime_mismatch=True,
        thesis_invalidated=True,
    )
    assert cls == "REGIME"

    cls, _, _ = classify_deterministic(thesis_invalidated=True)
    assert cls == "THESIS"

    cls, _, ev = classify_deterministic(is_win=False, net_r=-0.6, normal_variance_r=1.0)
    assert cls == "BAD_LUCK"
    assert any("normal_variance" in item for item in ev)


def test_parse_llm_commentary_fails_closed():
    valid_ids = {"ev-1", "ev-2"}

    # Malformed / empty / non-dict
    assert parse_llm_commentary(None, valid_ids) is None
    assert parse_llm_commentary("", valid_ids) is None
    assert parse_llm_commentary("{bad json", valid_ids) is None
    assert parse_llm_commentary('["not", "a", "dict"]', valid_ids) is None

    # Extra key (attempt to override mistake_class) rejected
    override_raw = json.dumps(
        {
            "abstain": False,
            "summary": "I think it was thesis",
            "evidence_ids": ["ev-1"],
            "confidence": 0.9,
            "mistake_class": "THESIS",
        }
    )
    assert parse_llm_commentary(override_raw, valid_ids) is None

    # Unknown evidence ID rejected
    unknown_ev = json.dumps(
        {
            "abstain": False,
            "summary": "Valid summary",
            "evidence_ids": ["ev-1", "ev-999"],
            "confidence": 0.5,
        }
    )
    assert parse_llm_commentary(unknown_ev, valid_ids) is None

    # Confidence out of bounds rejected
    bad_conf = json.dumps({"confidence": 1.5})
    assert parse_llm_commentary(bad_conf, valid_ids) is None

    # Valid commentary passes
    ok_raw = json.dumps(
        {
            "abstain": False,
            "summary": "Slippage spiked at open.",
            "evidence_ids": ["ev-1"],
            "confidence": 0.72,
        }
    )
    parsed = parse_llm_commentary(ok_raw, valid_ids)
    assert parsed == {
        "abstain": False,
        "summary": "Slippage spiked at open.",
        "evidence_ids": ["ev-1"],
        "confidence": 0.72,
    }


def test_llm_cannot_override_deterministic_class_and_malformed_fails_closed(tmp_path):
    store = _make_store(tmp_path)

    override_raw = json.dumps(
        {
            "abstain": False,
            "summary": "Override attempt",
            "evidence_ids": ["ev-1"],
            "confidence": 0.99,
            "mistake_class": "SYSTEM_DEFECT",
        }
    )
    rec = record_mistake(
        store,
        symbol="RELIANCE",
        horizon="SWING",
        verdict="LOSS",
        data_source="PAPER",
        is_win=False,
        classify_kwargs={"net_r": -0.5, "normal_variance_r": 1.0},
        llm_raw_commentary=override_raw,
        valid_evidence_ids={"ev-1"},
    )
    assert rec["mistake_class"] == "BAD_LUCK"
    assert rec["llm_commentary"] is None
    assert rec["bug_id"] is None

    rec_malformed = record_mistake(
        store,
        symbol="TCS",
        horizon="SWING",
        verdict="LOSS",
        data_source="SHADOW",
        is_win=False,
        classify_kwargs={"thesis_invalidated": True},
        llm_raw_commentary="{not-json",
        valid_evidence_ids={"ev-1"},
    )
    assert rec_malformed["mistake_class"] == "THESIS"
    assert rec_malformed["llm_commentary"] is None


def test_system_defect_writes_bug_list_and_audits(tmp_path):
    store = _make_store(tmp_path)

    rec = record_mistake(
        store,
        symbol="INFY",
        horizon="INTRADAY",
        verdict="ABORTED",
        data_source="PAPER",
        classify_kwargs={"system_defect": True},
        file_hint="backend/execution.py",
        bug_summary="Division by zero in stop sizing",
    )
    assert rec["mistake_class"] == "SYSTEM_DEFECT"
    assert rec["bug_id"] is not None

    with store.connect() as conn:
        bugs = list_bugs(conn, status="OPEN")
        assert len(bugs) == 1
        assert bugs[0]["mistake_id"] == rec["id"]
        assert bugs[0]["symbol"] == "INFY"
        assert bugs[0]["file_hint"] == "backend/execution.py"
        assert bugs[0]["summary"] == "Division by zero in stop sizing"
        assert bugs[0]["status"] == "OPEN"
        assert bugs[0]["evidence"] == ["system_defect_flag"]

        audit_row = conn.execute(
            "SELECT event, detail FROM audit_log WHERE event='learning_mistake_recorded' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert audit_row is not None
        payload = json.loads(audit_row[1])
        assert payload["mistake_id"] == rec["id"]
        assert payload["mistake_class"] == "SYSTEM_DEFECT"
        assert payload["bug_id"] == rec["bug_id"]


def test_lesson_eligibility():
    for cls in MISTAKE_CLASSES:
        row = {"mistake_class": cls, "data_source": "PAPER", "symbol": "HDFCBANK"}
        expected = cls not in NON_LESSON_CLASSES
        assert is_lesson_eligible(row) is expected

    # Excluded sources/symbols are never lesson eligible
    assert is_lesson_eligible({"mistake_class": "THESIS", "data_source": "SYNTHETIC", "symbol": "INFY"}) is False
    assert is_lesson_eligible({"mistake_class": "THESIS", "data_source": "FIXTURE", "symbol": "INFY"}) is False
    assert is_lesson_eligible({"mistake_class": "THESIS", "data_source": "PAPER", "symbol": "TEST_ABC"}) is False
    assert is_lesson_eligible({"mistake_class": "THESIS", "data_source": "BACKTEST", "symbol": "INFY"}) is False


@pytest.mark.parametrize(
    ("data_source", "symbol"),
    [
        ("SYNTHETIC", "RELIANCE"),
        ("FIXTURE", "RELIANCE"),
        ("LEGACY", "RELIANCE"),
        ("BACKTEST", "RELIANCE"),
        ("PAPER", "TEST_ABC"),
        ("SHADOW", "SYNTHETIC1"),
        ("PAPER", "SIMULATED_TEST_1"),
    ],
)
def test_record_mistake_rejects_excluded_provenance(tmp_path, data_source, symbol):
    store = _make_store(tmp_path)
    with pytest.raises(ValueError):
        record_mistake(
            store,
            symbol=symbol,
            horizon="SWING",
            verdict="LOSS",
            data_source=data_source,
            classify_kwargs={"thesis_invalidated": True},
        )


def test_repeat_count_wins_losses_blocked_and_counts(tmp_path):
    store = _make_store(tmp_path)

    r1 = record_mistake(
        store,
        symbol="SBIN",
        horizon="SWING",
        verdict="LOSS",
        data_source="PAPER",
        is_win=False,
        classify_kwargs={"thesis_invalidated": True},
    )
    r2 = record_mistake(
        store,
        symbol="SBIN",
        horizon="SWING",
        verdict="BLOCKED",
        data_source="SHADOW",
        is_blocked_candidate=True,
        classify_kwargs={"thesis_invalidated": True},
    )
    r3 = record_mistake(
        store,
        symbol="SBIN",
        horizon="INTRADAY",
        verdict="WIN",
        data_source="PAPER",
        is_win=True,
        classify_kwargs={"net_r": 2.1},
    )
    r4 = record_mistake(
        store,
        symbol="ICICIBANK",
        horizon="SWING",
        verdict="LOSS",
        data_source="PAPER",
        is_win=False,
        classify_kwargs={"regime_mismatch": True},
    )

    assert r1["repeat_count"] == 1
    assert r2["repeat_count"] == 2
    assert r2["is_blocked_candidate"] is True
    assert r3["mistake_class"] == "BAD_LUCK"
    assert r3["is_win"] is True
    assert r3["repeat_count"] == 1
    assert r4["mistake_class"] == "REGIME"

    with store.connect() as conn:
        all_rows = list_mistakes(conn)
        assert len(all_rows) == 4
        assert len(list_mistakes(conn, symbol="SBIN", mistake_class="THESIS")) == 2
        assert len(list_mistakes(conn, horizon="INTRADAY")) == 1
        assert len(list_mistakes(conn, data_source="SHADOW")) == 1

        counts = mistake_counts_by_class(conn)
        assert counts["THESIS"] == 2
        assert counts["BAD_LUCK"] == 1
        assert counts["REGIME"] == 1
        assert counts["SYSTEM_DEFECT"] == 0
        assert counts["DATA"] == 0
        assert counts["RULE"] == 0
        assert counts["EXECUTION"] == 0

        paper_counts = mistake_counts_by_class(conn, data_source="PAPER")
        assert paper_counts["THESIS"] == 1
        assert paper_counts["BAD_LUCK"] == 1
        assert paper_counts["REGIME"] == 1
