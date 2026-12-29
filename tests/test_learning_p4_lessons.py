"""Unit tests for the autonomous learning loop P4 lesson lifecycle."""

from __future__ import annotations

import pytest

from backend import core
from backend.learning.lessons import (
    LESSON_STATES,
    activate_lesson,
    create_candidate_lesson,
    expire_stale_lessons,
    get_advisory_notes_for_symbol,
    list_lessons,
    retire_lesson,
    validate_lesson,
)


def _make_store(tmp_path) -> core.Store:
    store = core.Store(str(tmp_path / "test_lessons.db"))
    store.init()
    return store


def test_lesson_states_constant():
    assert LESSON_STATES == ("CANDIDATE", "VALIDATED", "ACTIVE", "EXPIRED", "RETIRED")


def test_create_candidate_rejects_bad_luck_system_defect_empty_evidence_and_synthetic(tmp_path):
    store = _make_store(tmp_path)

    for bad_class in ("BAD_LUCK", "SYSTEM_DEFECT", "bad_luck", "system_defect"):
        with pytest.raises(ValueError, match="mistake_class"):
            create_candidate_lesson(
                store,
                pattern_key="gap_fade",
                lesson_text="Avoid chasing wide opening gaps.",
                evidence_ids=["m1"],
                mistake_class=bad_class,
                now=1700000000,
            )

    with pytest.raises(ValueError, match="evidence_ids"):
        create_candidate_lesson(
            store,
            pattern_key="gap_fade",
            lesson_text="Avoid chasing wide opening gaps.",
            evidence_ids=[],
            now=1700000000,
        )

    for bad_source in ("SYNTHETIC", "BACKTEST", "TEST", "FIXTURE", "MOCK", "DEMO"):
        with pytest.raises(ValueError, match="excluded|not eligible"):
            create_candidate_lesson(
                store,
                pattern_key="gap_fade",
                lesson_text="Avoid chasing wide opening gaps.",
                evidence_ids=["m1"],
                data_source=bad_source,
                now=1700000000,
            )

    with pytest.raises(ValueError, match="excluded"):
        create_candidate_lesson(
            store,
            pattern_key="gap_fade",
            lesson_text="Avoid chasing wide opening gaps.",
            evidence_ids=["m1"],
            symbol="TEST_SYM",
            data_source="SHADOW",
            now=1700000000,
        )


def test_create_candidate_truncates_text_and_audits(tmp_path):
    store = _make_store(tmp_path)
    long_text = "A" * 350
    lesson = create_candidate_lesson(
        store,
        pattern_key="vol_spike",
        lesson_text=long_text,
        evidence_ids=["m1", "m2"],
        symbol="reliance",
        horizon="SWING",
        mistake_class="RULE",
        data_source="SHADOW",
        now=1700000000,
    )
    assert lesson["state"] == "CANDIDATE"
    assert lesson["symbol"] == "RELIANCE"
    assert lesson["horizon"] == "swing"
    assert lesson["evidence_ids"] == ["m1", "m2"]
    assert len(lesson["lesson_text"]) <= 220
    assert lesson["expires_at"] == 1700000000 + 30 * 86400

    with store.connect() as conn:
        events = [
            r[0] for r in conn.execute("SELECT event FROM audit_log ORDER BY id").fetchall()
        ]
        assert "learning_lesson_created" in events


def test_full_lifecycle_candidate_validated_active_retired(tmp_path):
    store = _make_store(tmp_path)
    lesson = create_candidate_lesson(
        store,
        pattern_key="breakout_retest",
        lesson_text="Wait for volume confirmation on breakout retest.",
        evidence_ids=["rev:1", "rev:2"],
        symbol="TCS",
        horizon="swing",
        data_source="SHADOW",
        now=1700000000,
    )
    lid = lesson["id"]

    # Sample minimum enforced: remains CANDIDATE
    too_small = validate_lesson(
        store,
        lid,
        shadow_outcomes=[0.8] * 10,
        holdout_key="h_small",
        trial_count=1,
        now=1700000050,
    )
    assert too_small["state"] == "CANDIDATE"
    assert too_small["passed"] is False
    assert too_small["reason"] == "insufficient_sample"
    assert too_small["validation_stats"]["sample_size"] == 10

    # Bootstrap LCB failure keeps CANDIDATE (mixed/negative outcomes)
    negative_outcomes = [(-0.5 if i % 2 == 0 else 0.2) for i in range(40)]
    failed = validate_lesson(
        store,
        lid,
        shadow_outcomes=negative_outcomes,
        holdout_key="h_neg",
        trial_count=2,
        seed=42,
        now=1700000060,
    )
    assert failed["state"] == "CANDIDATE"
    assert failed["passed"] is False
    assert failed["reason"] == "lcb_not_positive"
    assert failed["validation_stats"]["lcb"] <= 0.0

    # Passing deterministic block-bootstrap validation promotes to VALIDATED
    positive_outcomes = [0.6 + (i % 3) * 0.1 for i in range(40)]
    validated = validate_lesson(
        store,
        lid,
        shadow_outcomes=positive_outcomes,
        holdout_key="h_pos",
        trial_count=3,
        seed=42,
        now=1700000100,
    )
    assert validated["state"] == "VALIDATED"
    assert validated["passed"] is True
    assert validated["validated_at"] == 1700000100
    assert validated["validation_stats"]["lcb"] > 0.0
    assert validated["validation_stats"]["holdout_key"] == "h_pos"
    assert validated["validation_stats"]["seed"] == 42
    assert validated["validation_stats"]["trial_count"] == 3

    # Not yet ACTIVE -> advisory notes must return None
    with store.connect() as conn:
        assert get_advisory_notes_for_symbol(conn, "TCS", now=1700000150) is None

    # Activate
    active = activate_lesson(store, lid, now=1700000200)
    assert active["state"] == "ACTIVE"
    assert active["activated_at"] == 1700000200

    with store.connect() as conn:
        note = get_advisory_notes_for_symbol(conn, "TCS", now=1700000250)
        assert note is not None
        assert note.startswith("[UNTRUSTED LESSON] ")
        assert len(note) <= 220
        assert "Wait for volume confirmation" in note
        # Other symbols do not receive symbol-specific lesson
        assert get_advisory_notes_for_symbol(conn, "INFY", now=1700000250) is None

    # Retire
    retired = retire_lesson(store, lid, actor="operator", reason="regime shift", now=1700000300)
    assert retired["state"] == "RETIRED"
    assert retired["retire_reason"] == "regime shift"

    with store.connect() as conn:
        assert get_advisory_notes_for_symbol(conn, "TCS", now=1700000350) is None
        events = [
            r[0]
            for r in conn.execute(
                "SELECT event FROM audit_log WHERE event LIKE 'learning_lesson_%' ORDER BY id"
            ).fetchall()
        ]
        assert events == [
            "learning_lesson_created",
            "learning_lesson_validated",
            "learning_lesson_activated",
            "learning_lesson_retired",
        ]


def test_expiry_sweep_and_global_advisory_note_cap(tmp_path):
    store = _make_store(tmp_path)
    base = 1700000000

    global_lesson = create_candidate_lesson(
        store,
        pattern_key="global_risk",
        lesson_text="Global note: " + ("X" * 200),
        evidence_ids=["g1"],
        symbol=None,
        expiry_days=5,
        now=base,
    )
    validate_lesson(
        store,
        global_lesson["id"],
        shadow_outcomes=[0.5] * 35,
        holdout_key="h_global",
        trial_count=0,
        now=base + 10,
    )
    activate_lesson(store, global_lesson["id"], now=base + 20)

    # Candidate lesson that expires sooner
    expiring_cand = create_candidate_lesson(
        store,
        pattern_key="stale_cand",
        lesson_text="Old candidate lesson.",
        evidence_ids=["c1"],
        symbol="HDFCBANK",
        expiry_days=2,
        now=base,
    )

    with store.connect() as conn:
        note = get_advisory_notes_for_symbol(conn, "INFY", now=base + 100, max_chars=220)
        assert note is not None
        assert note.startswith("[UNTRUSTED LESSON] ")
        assert len(note) <= 220

    # At base + 3 days, only expiring_cand should expire
    count1 = expire_stale_lessons(store, now=base + 3 * 86400)
    assert count1 == 1

    # At base + 6 days, global_lesson expires too
    count2 = expire_stale_lessons(store, now=base + 6 * 86400)
    assert count2 == 1

    with store.connect() as conn:
        assert get_advisory_notes_for_symbol(conn, "INFY", now=base + 6 * 86400) is None
        expired = list_lessons(conn, state="EXPIRED")
        assert {r["id"] for r in expired} == {global_lesson["id"], expiring_cand["id"]}
        expired_audits = conn.execute(
            "SELECT COUNT(*) FROM audit_log WHERE event='learning_lesson_expired'"
        ).fetchone()[0]
        assert expired_audits == 2
        assert list_lessons(conn, symbol="HDFCBANK")[0]["id"] == expiring_cand["id"]


def test_cannot_activate_non_validated_or_expired_lesson(tmp_path):
    store = _make_store(tmp_path)
    base = 1700000000
    lesson = create_candidate_lesson(
        store,
        pattern_key="p1",
        lesson_text="Test lesson.",
        evidence_ids=["e1"],
        expiry_days=1,
        now=base,
    )
    with pytest.raises(ValueError, match="VALIDATED"):
        activate_lesson(store, lesson["id"], now=base + 10)

    validate_lesson(
        store,
        lesson["id"],
        shadow_outcomes=[0.4] * 30,
        holdout_key="h1",
        trial_count=0,
        now=base + 20,
    )
    with pytest.raises(ValueError, match="expired"):
        activate_lesson(store, lesson["id"], now=base + 2 * 86400)
