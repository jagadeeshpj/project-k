"""Regression tests for ReviewDedupeGate admitted-only recording and WINDOW_PACED UI surfacing."""

from pathlib import Path

from backend.review_dedupe import ReviewDedupeGate


def test_should_review_record_false_does_not_suppress_unreviewed_symbols():
    gate = ReviewDedupeGate(ttl_seconds=300)
    now = 1_700_000_000

    # Repeated scans with record=False must never mark the symbol as already reviewed.
    assert gate.should_review("OLAELEC", "hash1", now=now, record=False) == (True, None)
    assert gate.should_review("OLAELEC", "hash1", now=now + 10, record=False) == (True, None)
    assert gate.should_review("OLAELEC", "hash1", now=now + 60, record=False) == (True, None)
    assert gate.stats()["tracked_symbols"] == 0
    assert gate.stats()["skip_counts"] == {}

    # Once actually admitted, record_reviewed stamps the hash for the TTL window.
    gate.record_reviewed("OLAELEC", "hash1", now=now + 65)
    assert gate.should_review("OLAELEC", "hash1", now=now + 90, record=False) == (False, "UNCHANGED_EVIDENCE_TTL")
    assert gate.stats()["skip_counts"]["UNCHANGED_EVIDENCE_TTL"] == 1

    # Different hash or material change still bypasses cleanly.
    assert gate.should_review("OLAELEC", "hash2", now=now + 95, record=False) == (True, None)
    assert gate.should_review("OLAELEC", "hash1", material_change=True, now=now + 95, record=False) == (True, None)
    # Material change with record=False does not overwrite the remembered hash.
    assert gate.should_review("OLAELEC", "hash1", now=now + 100, record=False) == (False, "UNCHANGED_EVIDENCE_TTL")

    # After TTL expires, symbol is eligible again.
    assert gate.should_review("OLAELEC", "hash1", now=now + 400, record=False) == (True, None)


def test_should_review_default_record_true_preserves_legacy_contract():
    gate = ReviewDedupeGate(ttl_seconds=300)
    now = 1_700_000_000
    assert gate.should_review("INFY", "hashA", now=now) == (True, None)
    assert gate.should_review("INFY", "hashA", now=now + 30) == (False, "UNCHANGED_EVIDENCE_TTL")


def test_home_js_surfaces_window_paced():
    home_js = (Path(__file__).resolve().parent.parent / "backend" / "static" / "ws" / "home.js").read_text(encoding="utf-8")
    assert "WINDOW_PACED" in home_js
    assert '"PACED"' in home_js
