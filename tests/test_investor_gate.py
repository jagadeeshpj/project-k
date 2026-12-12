import json

import pytest
from pydantic import ValidationError

from backend.core import Store
from backend.recovery import index_backups
from backend.investor_gate import GateSettings, latest_verdict, load_gate_settings, record_verdict, save_gate_settings


def test_schema_15_migration_with_backup(tmp_path):
    path = tmp_path / "old.db"
    with Store(str(path)).connect() as c:
        c.execute("DROP TABLE investor_gate_verdicts")
        c.execute("PRAGMA user_version=14")
    store = Store(str(path))
    assert "pre-schema-16" in [b["label"] for b in index_backups(str(path))]
    with store.connect() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 16
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='investor_gate_verdicts'").fetchone()


def test_settings_default_and_bounds(tmp_path):
    store = Store(str(tmp_path / "s.db"))
    assert load_gate_settings(store).stale_after_days == 135
    for bad in (29, 366):
        with pytest.raises(ValidationError):
            GateSettings(stale_after_days=bad)
    save_gate_settings(store, GateSettings(stale_after_days=200))
    assert load_gate_settings(store).stale_after_days == 200
    with store.connect() as conn:
        assert conn.execute("SELECT 1 FROM audit_log WHERE event='investor_gate_settings_applied'").fetchone()


def test_record_and_latest_verdict(tmp_path):
    store = Store(str(tmp_path / "v.db"))
    result = {"verdict": "HOLD", "data_state": "STALE", "reasons": ["old"], "flags": [{"k": 1}], "warnings": ["w"],
              "reporting_period_end": "2026-03-31", "publication_at": None, "source_retrieved_at": "2026-12-01"}
    with store.connect() as conn:
        record_verdict(conn, symbol="TCS", issuer="Tata", result=result, original_reviews={"a": 1}, forced=None,
                       threshold_days=135, now=100)
        newer = record_verdict(conn, symbol="TCS", issuer="Tata", result={**result, "verdict": "PASS", "data_state": "FRESH"},
                               original_reviews={"a": {"b": 2}}, forced={"by": "me"}, threshold_days=135, now=200)
        row = latest_verdict(conn, "TCS")
        assert row["id"] == newer and row["verdict"] == "PASS" and row["expires_at"] == 500
        assert json.loads(row["original_reviews"]) == {"a": {"b": 2}} and json.loads(row["forced"]) == {"by": "me"}
        assert json.loads(row["reasons"]) == ["old"]
        assert json.loads(row["warnings"]) == ["w"]
        assert latest_verdict(conn, "NONE") is None


def test_first_record_fields_exact_symbol_and_tiebreak(tmp_path):
    store = Store(str(tmp_path / "t.db"))
    result = {"verdict": "HOLD", "data_state": "STALE", "reasons": [], "flags": [{"k": 1}]}
    with store.connect() as conn:
        first = record_verdict(conn, symbol="INFY", issuer=None, result=result, original_reviews={}, forced=None,
                               threshold_days=135, now=100)
        row = latest_verdict(conn, "INFY")
        assert json.loads(row["flags"]) == [{"k": 1}] and row["forced"] is None and json.loads(row["warnings"]) == []
        assert latest_verdict(conn, "BSE:INFY") is None
        record_verdict(conn, symbol="BSE:TCS", issuer=None, result=result, original_reviews={}, forced=None,
                       threshold_days=135, now=100)
        assert latest_verdict(conn, "TCS") is None
        second = record_verdict(conn, symbol="INFY", issuer=None, result=result, original_reviews={}, forced=None,
                                threshold_days=135, now=100)
        assert second > first and latest_verdict(conn, "INFY")["id"] == second


# ---- gate evaluation (Task 3) ----
from backend.engine import CriticalReview, Review  # noqa: E402
from backend.investor_gate import evaluate_gate, forced_override  # noqa: E402

GOOD = "Promoter pledge rose sharply and ACME must explain the funding need before approval."


def _flag(n, subject, severity="CRITICAL", confirmed=True, code="PLEDGE_UP"):
    return {"id": f"{code}:{n}", "code": code, "severity": severity, "confirmed": confirmed, "subject": subject,
            "message": "m", "evidence_key": "investor_analysis", "as_of": "2026-09-30"}


def _analysis(state="FRESH", flags=(), age=40):
    return {"earnings_view": {"data_state": state, "reporting_period_end": "2026-09-30" if state != "MISSING" else None,
                              "publication_at": None, "source_retrieved_at": "2026-12-10T00:00:00Z", "age_days": age},
            "red_flags": list(flags)}


def _cr(*entries):
    return Review(decision="HOLD", evidence=["investor_analysis"], rationale="r", limitations="l", objections=[],
                  ) if not entries else CriticalReview(decision="HOLD", evidence=["investor_analysis"], rationale="r",
                                                       limitations="l", objections=[], flag_reviews=list(entries))


def _fr(code, assessment=GOOD, evidence=("investor_analysis",), status="RESOLVED"):
    return {"code": code, "issue": "i", "evidence": list(evidence), "assessment": assessment, "status": status}


VIS = {"investor_analysis", "fundamentals"}


def test_gate_fresh_passes():
    r = evaluate_gate(_analysis(), None, VIS)
    assert r["verdict"] == "PASS" and r["data_state"] == "FRESH" and r["reasons"] == []


def test_gate_stale_holds_and_names_statement():
    r = evaluate_gate(_analysis("STALE", age=200), None, VIS)
    assert r["verdict"] == "HOLD"
    assert r["reasons"] == ["Consolidated quarterly income statement ends 2026-09-30 (200 days old; limit 135)"]


def test_gate_missing_quarterly_insufficient():
    r = evaluate_gate(_analysis("MISSING", age=None), None, VIS)
    assert r["verdict"] == "INSUFFICIENT_DATA"
    assert r["reasons"] == ["Consolidated quarterly income statement unavailable"]


def test_gate_multiple_flags_each_required():
    flags = [_flag(1, "ACME"), _flag(2, "ACME", code="LEGAL")]
    r = evaluate_gate(_analysis(flags=flags), _cr(_fr("PLEDGE_UP:1")), VIS)
    assert r["verdict"] == "HOLD"
    assert any("LEGAL:2" in x for x in r["reasons"]) and not any("Critical flag PLEDGE_UP:1 unresolved" in x for x in r["reasons"])
    assert any("PLEDGE_UP:1" in x and "requires fresh data" in x for x in r["reasons"])


def test_gate_one_unresolved_critical_blocks():
    r = evaluate_gate(_analysis(flags=[_flag(1, "ACME")]), _cr(_fr("PLEDGE_UP:1", status="UNRESOLVED")), VIS)
    assert r["verdict"] == "HOLD" and r["flags"][0]["addressed"] is True and r["flags"][0]["status"] == "UNRESOLVED"


def test_gate_all_flags_addressed_passes():
    flags = [_flag(1, "ACME", severity="WARNING"), _flag(2, "ACME", severity="WARNING", code="LEGAL")]
    r = evaluate_gate(_analysis(flags=flags), _cr(_fr("PLEDGE_UP:1"), _fr("LEGAL:2")), VIS)
    assert r["verdict"] == "PASS" and all(f["addressed"] and f["status"] == "RESOLVED" for f in r["flags"])


def test_confirmed_critical_resolved_by_ai_still_holds():
    r = evaluate_gate(_analysis(flags=[_flag(1, "ACME")]), _cr(_fr("PLEDGE_UP:1")), VIS)
    f = r["flags"][0]
    assert r["verdict"] == "HOLD" and f["addressed"] is True and f["status"] == "RESOLVED"
    assert r["reasons"] == ["Confirmed critical flag PLEDGE_UP:1 (ACME) requires fresh data; AI review cannot clear it"]


def test_fresh_data_without_flag_passes():
    assert evaluate_gate(_analysis(flags=[]), _cr(_fr("PLEDGE_UP:1")), VIS)["verdict"] == "PASS"


def test_gate_generic_assessment_rejected():
    r = evaluate_gate(_analysis(flags=[_flag(1, "ACME")]),
                      _cr(_fr("PLEDGE_UP:1", assessment="No major concerns here at all, all good overall fine.")), VIS)
    f = r["flags"][0]
    assert r["verdict"] == "HOLD" and f["addressed"] is False and f["status"] == "UNRESOLVED" and f["rejection_reason"]


def test_gate_unknown_or_duplicate_codes_ignored():
    flags = [_flag(1, "ACME"), _flag(2, "ACME", code="LEGAL")]
    r = evaluate_gate(_analysis(flags=flags), _cr(_fr("PLEDGE_UP:1"), _fr("PLEDGE_UP:1"), _fr("NOPE:9")), VIS)
    assert r["verdict"] == "HOLD"
    assert [f["addressed"] for f in r["flags"]] == [True, False]


def test_gate_unseen_evidence_or_short_or_no_subject_rejected():
    fl = [_flag(1, "ACME")]
    for entry in (_fr("PLEDGE_UP:1", evidence=["ghost"]), _fr("PLEDGE_UP:1", evidence=[]),
                  _fr("PLEDGE_UP:1", assessment="ACME short."),
                  _fr("PLEDGE_UP:1", assessment="The funding need was explained in detail by the board of directors.")):
        assert evaluate_gate(_analysis(flags=fl), _cr(entry), VIS)["verdict"] == "HOLD"


def test_gate_warning_unaddressed_only_warns():
    r = evaluate_gate(_analysis(flags=[_flag(1, "ACME", "WARNING", False)]), None, VIS)
    assert r["verdict"] == "PASS" and len(r["warnings"]) == 1


def test_gate_unconfirmed_critical_does_not_block():
    assert evaluate_gate(_analysis(flags=[_flag(1, "ACME", confirmed=False)]), None, VIS)["verdict"] == "PASS"


def test_forced_override():
    hold = evaluate_gate(_analysis("STALE", age=200), None, VIS)
    orig = Review(decision="APPROVE", evidence=["investor_analysis"], rationale="r", limitations="l", objections=[])
    f = forced_override(orig, hold)
    assert f["forced_role"] == "Critical Review" and f["original_decision"] == "APPROVE" and f["forced_decision"] == "HOLD"
    assert forced_override(orig, evaluate_gate(_analysis(), None, VIS)) is None


def _raw_cr(**extra):
    base = {"decision": "HOLD", "evidence": ["investor_analysis"], "rationale": "r", "limitations": "l", "objections": []}
    return CriticalReview.model_validate_json(json.dumps({**base, **extra}))


def test_malformed_flag_reviews_validate_and_gate_unresolved():
    good = _fr("PLEDGE_UP:1")
    cases = [{"flag_reviews": [{**good, "assessment": GOOD + "x" * 400}]},
             {"flag_reviews": [{**good, "status": "PARTIAL"}]},
             {"flag_reviews": [good] * 7 and [{**good, "code": "Z:%d" % i} for i in range(7)]},
             {"flag_reviews": [{**good, "extra": 1}]},
             {"flag_reviews": None}, {"flag_reviews": "oops"}]
    for extra in cases:
        cr = _raw_cr(**extra)  # must not raise
        assert len(cr.flag_reviews) <= 6
        r = evaluate_gate(_analysis(flags=[_flag(1, "ACME")]), cr, VIS)
        assert r["verdict"] == "HOLD" and r["flags"][0]["addressed"] is False and r["flags"][0]["status"] == "UNRESOLVED"
    r = evaluate_gate(_analysis(flags=[_flag(1, "ACME")]), _raw_cr(flag_reviews=[{**good, "status": "PARTIAL"}]), VIS)
    assert r["flags"][0]["rejection_reason"] == "malformed entry"
    assert CriticalReview.model_json_schema()["properties"]["flag_reviews"]["items"]["properties"]["status"]


def test_gate_whitespace_padding_rejected():
    r = evaluate_gate(_analysis(flags=[_flag(1, "pledge")]), _cr(_fr("PLEDGE_UP:1", assessment="pledge" + " " * 40)), VIS)
    assert r["verdict"] == "HOLD"


def test_gate_generic_variants_rejected():
    for g in ("No-major concerns", "nothing  material", "N.A.", "looks-fine", "not a concern"):
        text = f"ACME {g} about this flag after reading the filings carefully today."
        r = evaluate_gate(_analysis(flags=[_flag(1, "ACME")]), _cr(_fr("PLEDGE_UP:1", assessment=text)), VIS)
        assert r["verdict"] == "HOLD", g


def test_gate_fresh_view_but_age_over_limit_holds_and_reports_threshold():
    r = evaluate_gate(_analysis("FRESH", age=500), None, VIS, stale_after_days=135)
    assert r["verdict"] == "HOLD" and r["data_state"] == "STALE" and r["threshold_days"] == 135
    assert "limit 135" in r["reasons"][0]
    assert evaluate_gate(_analysis("FRESH", age=500), None, VIS, stale_after_days=600)["verdict"] == "PASS"


def test_gate_malformed_flag_never_raises():
    r = evaluate_gate(_analysis(flags=[{"severity": "CRITICAL", "confirmed": True, "subject": ""}]), None, VIS)
    assert r["verdict"] == "HOLD"


def test_critical_review_schema_accepts_missing_flag_reviews():
    raw = json.dumps({"decision": "HOLD", "evidence": ["a"], "rationale": "r", "limitations": "l", "objections": []})
    assert CriticalReview.model_validate_json(raw).flag_reviews == []
    assert "flag_reviews" in CriticalReview.model_json_schema()["required"]


@pytest.mark.parametrize("severity", [None, "HIGH", "", "warning"])
def test_unknown_severity_fails_closed_even_with_valid_review(severity):
    f = _flag(1, "ACME", severity=severity)
    r = evaluate_gate(_analysis(flags=[f]), _cr(_fr("PLEDGE_UP:1")), VIS)
    assert r["verdict"] != "PASS"


@pytest.mark.parametrize("confirmed", [1, "true", None])
def test_non_bool_confirmed_fails_closed_even_with_valid_review(confirmed):
    f = _flag(1, "ACME", severity="WARNING", confirmed=confirmed)
    r = evaluate_gate(_analysis(flags=[f]), _cr(_fr("PLEDGE_UP:1")), VIS)
    assert r["verdict"] != "PASS" and r["flags"][0]["id"] == "MALFORMED"


@pytest.mark.parametrize("bad", ["MISSING", {}, "", 0, None, False])
def test_missing_or_non_list_red_flags_fail_closed(bad):
    a = _analysis()
    if bad == "MISSING":
        del a["red_flags"]
    else:
        a["red_flags"] = bad
    r = evaluate_gate(a, _cr(), VIS)
    assert r["verdict"] == "HOLD" and r["flags"][0]["id"] == "MALFORMED"


def test_empty_red_flags_list_is_valid():
    a = _analysis()
    a["red_flags"] = []
    assert evaluate_gate(a, _cr(), VIS)["verdict"] == "PASS"
