"""QA edge cases for investor analysis (spec sections 9 and 10). Pure code plus the verdict table."""
import json
import math
import time
from datetime import date
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from backend.core import Store
from backend.investor_analysis import earnings_view, investor_summary, ownership_view, red_flags, tag_news
from backend.investor_gate import GateSettings, evaluate_gate, forced_override, latest_verdict, record_verdict

TODAY = date(2026, 12, 10)
NAN = float("nan")


def row(period, rev=100.0, op=20.0, net=10.0, **extra):
    return {"period_ending": period, "revenue_cr": rev, "operating_profit_cr": op, "net_profit_cr": net, **extra}


def four_quarters():
    return [row("2026-09-30"), row("2026-06-30"), row("2026-03-31"), row("2025-12-31")]


def hist(*pairs):
    return [{"period": p, "value": v} for p, v in pairs]


def holdings(**cats):
    return [{"category": k, "history": v} for k, v in cats.items()]


# ---------------------------------------------------------------- earnings_view: bad periods

def test_empty_none_and_non_list_rows_are_missing():
    for rows in ([], None, [None, "x", 5], [{"period_ending": ""}, {"period_ending": None}], "abc", {}):
        v = earnings_view(rows, TODAY)
        assert v["data_state"] == "MISSING" and v["latest"] is None and v["age_days"] is None


def test_blank_and_none_period_rows_skipped_next_to_valid_row():
    v = earnings_view([row(""), row(None), row("2026-09-30")], TODAY)
    assert v["data_state"] == "FRESH" and v["reporting_period_end"] == "2026-09-30"


def test_malformed_period_only_is_missing_not_crash():
    assert earnings_view([row("2026-13-01")], TODAY)["data_state"] == "MISSING"


def test_malformed_period_beside_valid_row_uses_valid_row():
    v = earnings_view([row("2026-13-01"), row("2026-09-30")], TODAY)
    assert v["reporting_period_end"] == "2026-09-30"


@pytest.mark.parametrize("bad", [20260930, date(2026, 9, 30), ["2026-09-30"], "not-a-date", "Sep 2026"])
def test_non_iso_period_does_not_crash(bad):
    assert earnings_view([row(bad)], TODAY)["data_state"] == "MISSING"


def test_mixed_str_and_int_periods_do_not_crash():
    assert earnings_view([row(20260930), row("2026-09-30")], TODAY)["data_state"] == "FRESH"


def test_unsorted_input_equals_sorted_input():
    rows = four_quarters()
    a = earnings_view(rows, TODAY)
    b = earnings_view(list(reversed(rows)), TODAY)
    c = earnings_view([rows[2], rows[0], rows[3], rows[1]], TODAY)
    assert a == b == c and a["ttm"]["revenue_cr"] == 400.0


def test_duplicate_periods_never_inflate_ttm():
    rows = [row("2026-09-30"), row("2026-09-30"), row("2026-06-30"), row("2026-03-31")]
    v = earnings_view(rows, TODAY)
    assert v["ttm"] is None  # three distinct quarters only


def test_ttm_with_missing_or_string_component_is_none_not_zero():
    rows = four_quarters()
    rows[2]["revenue_cr"] = None
    rows[3]["net_profit_cr"] = "12"
    t = earnings_view(rows, TODAY)["ttm"]
    assert t["revenue_cr"] is None and t["net_profit_cr"] is None and t["operating_profit_cr"] == 80.0


def test_three_quarters_has_no_ttm_and_gap_has_no_ttm():
    assert earnings_view(four_quarters()[:3], TODAY)["ttm"] is None
    gap = [row("2026-09-30"), row("2026-06-30"), row("2025-12-31"), row("2025-09-30")]
    assert earnings_view(gap, TODAY)["ttm"] is None


# ---------------------------------------------------------------- earnings_view: age boundaries

def test_age_135_is_fresh_and_136_is_stale():
    # 2026-12-10 minus 135 days = 2026-07-28
    assert earnings_view([row("2026-07-28")], TODAY)["age_days"] == 135
    assert earnings_view([row("2026-07-28")], TODAY)["data_state"] == "FRESH"
    v = earnings_view([row("2026-07-27")], TODAY)
    assert v["age_days"] == 136 and v["data_state"] == "STALE"


def test_custom_threshold_boundary():
    assert earnings_view([row("2026-07-28")], TODAY, stale_after_days=134)["data_state"] == "STALE"
    assert earnings_view([row("2026-07-28")], TODAY, stale_after_days=135)["data_state"] == "FRESH"


def test_future_dated_period_negative_age_no_crash():
    v = earnings_view([row("2027-03-31")], TODAY)
    # SUSPICION (not asserted as bug): a future quarter end is reported FRESH with negative age.
    assert v["age_days"] < 0 and v["data_state"] in ("FRESH", "MISSING", "STALE")


# ---------------------------------------------------------------- earnings_view: numeric edge cases

def test_operating_zero_vs_none():
    zero = earnings_view([row("2026-09-30", op=0, net=5)], TODAY)["flags"]
    none = earnings_view([row("2026-09-30", op=None, net=5)], TODAY)["flags"]
    assert "ONE_OFF_PROFIT" in zero and "NO_OPERATING_LINE" not in zero
    assert none == ["NO_OPERATING_LINE"]


def test_missing_operating_key_is_no_operating_line_never_zero():
    r = {"period_ending": "2026-09-30", "revenue_cr": 10, "net_profit_cr": 1}
    v = earnings_view([r], TODAY)
    assert v["latest"]["operating_profit_cr"] is None and "NO_OPERATING_LINE" in v["flags"]


def test_negative_and_zero_revenue_do_not_crash_or_vanish():
    v = earnings_view([row("2026-09-30", rev=-50.0, op=-5, net=-9), row("2025-09-30", rev=0, op=0, net=0)], TODAY)
    assert v["latest"]["revenue_cr"] == -50.0 and v["year_ago"]["revenue_cr"] == 0
    assert "PROFIT_DOWN_YOY" in v["flags"]


def test_profit_down_requires_numeric_year_ago():
    rows = [row("2026-09-30", net=1), row("2025-09-30", net=None)]
    assert "PROFIT_DOWN_YOY" not in earnings_view(rows, TODAY)["flags"]
    rows = [row("2026-09-30", net=1), row("2025-09-30", net="100")]
    assert "PROFIT_DOWN_YOY" not in earnings_view(rows, TODAY)["flags"]


def test_strings_in_numeric_fields_do_not_crash():
    r = row("2026-09-30", rev="n/a", op="x", net="y", operating_margin_pct="z", revenue_yoy_pct="5%")
    ago = row("2025-09-30", operating_margin_pct="q")
    v = earnings_view([r, ago], TODAY)
    assert "revenue_pct" not in v["yoy"] and "operating_margin_pp" not in v["yoy"]
    assert "NO_OPERATING_LINE" in v["flags"]  # string op is not a number, so it is missing


def test_nan_is_treated_as_missing_and_output_is_strict_json():
    rows = four_quarters()
    rows[0]["revenue_cr"] = NAN
    rows[0]["revenue_yoy_pct"] = NAN
    json.dumps(earnings_view(rows, TODAY), allow_nan=False)


def test_nan_component_gives_ttm_none():
    rows = four_quarters()
    rows[1]["net_profit_cr"] = NAN
    assert earnings_view(rows, TODAY)["ttm"]["net_profit_cr"] is None


def test_nan_net_profit_does_not_fabricate_flags():
    f = earnings_view([row("2026-09-30", net=NAN), row("2025-09-30", net=100)], TODAY)["flags"]
    assert "PROFIT_DOWN_YOY" not in f and "ONE_OFF_PROFIT" not in f


def test_yoy_margin_pp_computed_and_year_ago_matched_by_quarter():
    rows = [row("2026-09-30", operating_margin_pct=20.0), row("2025-09-30", operating_margin_pct=25.5)]
    assert earnings_view(rows, TODAY)["yoy"]["operating_margin_pp"] == -5.5
    # 11 months earlier is not the same quarter
    assert earnings_view([row("2026-09-30"), row("2025-10-31")], TODAY)["year_ago"] is None


# ---------------------------------------------------------------- ownership_view

@pytest.mark.parametrize("sh", [[{"category": "promoters"}], [{"category": "promoters", "history": None}],
                                [{"category": "promoters", "history": []}]])
def test_ownership_category_without_history_is_unavailable(sh):
    assert ownership_view(sh)["available"] is False


@pytest.mark.parametrize("sh", [None, {}, [], "x", 5, [None, "a", 3], [{"history": hist(("Sep 2026", 50))}]])
def test_ownership_unavailable_inputs(sh):
    o = ownership_view(sh)
    assert o["available"] is False and o["periods"] == [] and o["series"] == {}
    assert o["pledge"]["value"] is None and o["pledge"]["note"] == "not reported"


def test_ownership_unknown_category_ignored():
    o = ownership_view(holdings(retail=hist(("Sep 2026", 20), ("Jun 2026", 21))))
    assert o["available"] is False and o["series"] == {}


def test_ownership_single_period_has_no_delta_not_zero():
    s = ownership_view(holdings(promoters=hist(("Sep 2026", 50.0))))["series"]["promoters"]
    assert s["delta_pp"] is None and s["trend"] is None and s["comparable"] is False


def test_ownership_none_value_is_none_not_zero():
    s = ownership_view(holdings(promoters=hist(("Sep 2026", None), ("Jun 2026", 50.0))))["series"]["promoters"]
    assert s["delta_pp"] is None and s["values"][0] is None and s["trend"] is None


def test_ownership_string_and_nan_values_are_not_numbers():
    s = ownership_view(holdings(promoters=hist(("Sep 2026", "49"), ("Jun 2026", 50.0))))["series"]["promoters"]
    assert s["delta_pp"] is None


def test_ownership_nan_value_is_missing():
    s = ownership_view(holdings(promoters=hist(("Sep 2026", NAN), ("Jun 2026", 50.0))))["series"]["promoters"]
    assert s["delta_pp"] is None and s["trend"] is None


def test_ownership_trend_boundary_025():
    def trend(a, b):
        return ownership_view(holdings(fii=hist(("Sep 2026", a), ("Jun 2026", b))))["series"]["fii"]["trend"]
    assert trend(10.25, 10.0) == "flat" and trend(10.26, 10.0) == "up" and trend(9.74, 10.0) == "down"


def test_ownership_non_adjacent_periods_not_comparable_and_downgraded():
    own = ownership_view(holdings(promoters=hist(("Sep 2026", 40.0), ("Mar 2026", 50.0))))
    assert own["series"]["promoters"]["comparable"] is False
    f = red_flags(None, own, [])
    assert [x["code"] for x in f] == ["PROMOTER_STAKE_DOWN"] and f[0]["severity"] == "WARNING" and f[0]["confirmed"] is False


def test_ownership_bad_period_labels_not_comparable():
    own = ownership_view(holdings(promoters=hist(("2026-09-30", 40.0), ("2026-06-30", 50.0))))
    assert own["series"]["promoters"]["comparable"] is False


def test_ownership_caps_at_four_periods_and_case_insensitive_category():
    h = hist(("Sep 2026", 1), ("Jun 2026", 2), ("Mar 2026", 3), ("Dec 2025", 4), ("Sep 2025", 5))
    o = ownership_view([{"category": "  PROMOTERS ", "history": h}])
    assert len(o["periods"]) == 4 and o["series"]["promoters"]["values"] == [1, 2, 3, 4]


def test_pledge_only_reported_without_other_series():
    o = ownership_view(holdings(pledge=hist(("Sep 2026", 5.0), ("Jun 2026", 1.0))))
    assert o["pledge"]["value"] == 5.0 and o["pledge"]["note"] == "reported"


def test_pledge_rise_detected_even_without_other_series():
    o = ownership_view(holdings(pledge=hist(("Sep 2026", 20.0), ("Jun 2026", 5.0))))
    assert o["pledge"]["delta_pp"] == 15.0


def test_pledge_series_with_lagging_periods_uses_own_periods():
    o = ownership_view(holdings(promoters=hist(("Sep 2026", 50.0), ("Jun 2026", 50.0)),
                                pledge=hist(("Jun 2026", 20.0), ("Mar 2026", 5.0))))
    assert o["pledge"]["delta_pp"] == 15.0


def test_pledge_value_none_is_not_reported_as_zero():
    o = ownership_view(holdings(promoters=hist(("Sep 2026", 50), ("Jun 2026", 50)), pledge=hist(("Sep 2026", None))))
    assert o["pledge"]["value"] is None


# ---------------------------------------------------------------- tag_news

@pytest.mark.parametrize("title", [None, 12345, 3.5, ["list"], {"k": 1}, "", "   "])
def test_tag_news_weird_titles_do_not_crash(title):
    out = tag_news([{"title": title}])
    assert len(out) == 1 and isinstance(out[0]["tags"], list) and out[0]["kind"] == "headline"


@pytest.mark.parametrize("bad", [None, "headline text", 5, ["x"]])
def test_tag_news_non_dict_article_does_not_crash(bad):
    tag_news([bad, {"title": "ok"}])


def test_red_flags_non_dict_article_does_not_crash():
    red_flags(None, None, [None, {"title": "Auditor resigns", "kind": "filing"}])


def test_tag_news_none_and_empty():
    assert tag_news(None) == [] and tag_news([]) == []


def test_tag_news_headline_alias_and_non_string_kind():
    a = tag_news([{"headline": "Auditor resigns citing concerns", "kind": 7}])[0]
    assert "governance" in a["tags"] and a["important"] is True and a["kind"] == 7
    assert tag_news([{"title": "x", "kind": None}])[0]["kind"] == "headline"
    # non-string kind can never make a flag confirmed
    f = red_flags(None, None, [{"title": "Auditor resigns", "kind": 7}, {"title": "Auditor resigns", "kind": ["filing"]}])
    assert [x["severity"] for x in f] == ["WARNING", "WARNING"]


def test_tag_news_unicode_and_hindi_titles():
    arts = [{"title": "कंपनी के CEO ने इस्तीफा दिया"}, {"title": "भारी जुर्माना और धोखाधड़ी (fraud) का आरोप"},
            {"title": "İstanbul ÉARNINGS — Q2 results ✓"}]
    out = tag_news(arts)
    assert "management" in out[0]["tags"] and "governance" in out[1]["tags"] and "results" in out[2]["tags"]


def test_hindi_only_title_untagged_not_crash():
    assert tag_news([{"title": "धोखाधड़ी का मामला"}])[0]["tags"] == []  # documented gap: no Hindi keywords


def test_tag_news_very_long_title_fast_and_correct():
    t0 = time.time()
    out = tag_news([{"title": "x " * 500000 + "fraud alleged"}])
    assert "governance" in out[0]["tags"] and time.time() - t0 < 5


def test_tag_news_many_negated_matches_is_linear_enough():
    t0 = time.time()
    tag_news([{"title": "no fraud " * 20000}])
    assert time.time() - t0 < 2


def test_negation_no_penalty_gives_no_flag():
    assert tag_news([{"title": "No penalty imposed"}])[0]["tags"] == []
    assert red_flags(None, None, [{"title": "No penalty imposed", "kind": "filing"}]) == []
    for t in ("Without any penalty", "nil fraud reported", "NO FRAUD found"):
        assert red_flags(None, None, [{"title": t, "kind": "filing"}]) == []


def test_distant_negator_does_not_suppress_critical_governance_filing():
    f = red_flags(None, None, [{"title": "Promoter raided with no warning over fraud", "kind": "filing"}])
    assert len(f) == 1 and f[0]["code"] == "GOVERNANCE" and f[0]["severity"] == "CRITICAL" and f[0]["confirmed"] is True


def test_negator_in_other_clause_does_not_suppress():
    f = red_flags(None, None, [{"title": "No dividend declared, SEBI order on penalty", "kind": "filing"}])
    assert [x["code"] for x in f] == ["LEGAL"]


def test_one_negated_one_real_keyword_still_flags():
    f = red_flags(None, None, [{"title": "No fraud found but auditor resigns", "kind": "filing"}])
    assert [x["code"] for x in f] == ["GOVERNANCE"]


def test_headline_governance_is_unconfirmed_warning():
    f = red_flags(None, None, [{"title": "Forensic audit ordered", "kind": "headline"}, {"title": "SEBI order issued"}])
    assert all(x["severity"] == "WARNING" and x["confirmed"] is False for x in f) and len(f) == 2


def test_filing_kind_case_and_whitespace_insensitive():
    f = red_flags(None, None, [{"title": "Auditor resigns", "kind": "Filing"}])
    assert f[0]["severity"] == "CRITICAL"


def test_governance_and_legal_in_one_title_both_flagged():
    f = red_flags(None, None, [{"title": "SEBI order over fraud", "kind": "filing"}])
    assert sorted(x["code"] for x in f) == ["GOVERNANCE", "LEGAL"]


def test_substring_keywords_do_not_overmatch():
    assert tag_news([{"title": "Operating dealership update"}])[0]["tags"] in ([], ["deal"])  # 'deal' prefix match documented
    assert "rating" not in tag_news([{"title": "Operating cooperation"}])[0]["tags"]


def test_rating_downgrade_important_but_upgrade_not():
    d, u = tag_news([{"title": "Brokerage downgrade on stock"}, {"title": "Brokerage upgrade on stock"}])
    assert d["important"] is True and u["important"] is False


# ---------------------------------------------------------------- red_flags counts

def test_red_flags_zero_inputs():
    assert red_flags(None, None, None) == []
    assert red_flags({}, {}, []) == []
    assert red_flags(earnings_view([], TODAY), ownership_view(None), []) == []


def test_red_flags_one_flag_shape():
    f = red_flags(None, None, [{"title": "Fraud probe", "kind": "filing", "published_at": "2026-12-01"}])
    assert f == [{"id": "GOVERNANCE:1", "code": "GOVERNANCE", "severity": "CRITICAL", "confirmed": True, "subject": "fraud",
                  "message": "Fraud probe", "evidence_key": "news", "as_of": "2026-12-01"}]


def test_red_flags_ten_flags_unique_ids_and_message_cap():
    news = [{"title": f"Fraud case {i} " + "z" * 300, "kind": "filing"} for i in range(10)]
    f = red_flags(None, None, news)
    assert len(f) == 10 and len({x["id"] for x in f}) == 10 and f[-1]["id"] == "GOVERNANCE:10"
    assert all(len(x["message"]) <= 120 for x in f)


def test_red_flags_promoter_threshold_and_pledge_up():
    def own(p_new, pl_new):
        return ownership_view(holdings(promoters=hist(("Sep 2026", p_new), ("Jun 2026", 50.0)),
                                       pledge=hist(("Sep 2026", pl_new), ("Jun 2026", 10.0))))
    assert [x["code"] for x in red_flags(None, own(49.01, 10.0), [])] == []
    f = red_flags(None, own(49.0, 10.5), [])
    assert [x["code"] for x in f] == ["PROMOTER_STAKE_DOWN", "PLEDGE_UP"] and all(x["severity"] == "CRITICAL" for x in f)
    assert red_flags(None, own(50, 9.0), []) == []


def test_red_flags_earnings_flags_are_warnings():
    v = earnings_view([row("2026-09-30", op=1, net=5), row("2025-09-30", net=50)], TODAY)
    f = red_flags(v, None, [])
    assert {x["code"] for x in f} == {"ONE_OFF_PROFIT", "PROFIT_DOWN_YOY"} and all(x["severity"] == "WARNING" for x in f)


def test_red_flags_all_flag_ids_are_unique_across_sources():
    v = earnings_view([row("2026-09-30", op=None)], TODAY)
    f = red_flags(v, None, [{"title": "Auditor resigns", "kind": "filing"}] * 3)
    assert len({x["id"] for x in f}) == len(f) == 4


# ---------------------------------------------------------------- investor_summary

def test_summary_missing_data_is_none_not_zero():
    s = investor_summary(earnings_view([], TODAY), ownership_view(None), [], [])
    assert s["earnings"]["state"] == "MISSING" and s["earnings"]["revenue_cr"] is None and s["earnings"]["net_profit_cr"] is None
    assert s["ownership"] == {"available": False, "promoter_delta_pp": None, "pledge": None}


def test_summary_none_inputs_do_not_crash():
    s = investor_summary(None, None, None, None)
    assert s["flags"] == [] and s["news"] == []


def test_summary_at_most_1200_chars_with_50_articles_and_10_flags():
    arts = tag_news([{"title": f"Auditor resigns over fraud, results profit {i} " + "w" * 80, "kind": "filing"} for i in range(50)])
    flags = red_flags(None, None, arts[:10])
    assert len(flags) >= 10
    e = earnings_view(four_quarters(), TODAY)
    o = ownership_view(holdings(promoters=hist(("Sep 2026", 45.0), ("Jun 2026", 50.0))))
    s = investor_summary(e, o, arts, flags)
    assert len(json.dumps(s)) <= 1200 and len(s["flags"]) <= 8 and len(s["news"]) <= 3


def test_summary_1200_with_hindi_titles():
    arts = tag_news([{"title": ("कंपनी के CEO ने इस्तीफा दिया " * 5)} for _ in range(50)])
    flags = red_flags(None, None, [{"title": "Auditor resigns", "kind": "filing"}] * 10)
    assert len(json.dumps(investor_summary(None, None, arts, flags))) <= 1200


def test_summary_budget_with_garbage_numeric_field():
    e = earnings_view([row("2026-09-30", rev="x" * 5000)], TODAY)
    assert len(json.dumps(investor_summary(e, None, [], []))) <= 1200


def test_summary_untagged_news_does_not_crash():
    investor_summary(None, None, [{"title": "x", "important": True}], [])


# ---------------------------------------------------------------- evaluate_gate

VISIBLE = {"fundamental", "ownership", "news"}
CRIT = {"id": "GOVERNANCE:1", "code": "GOVERNANCE", "severity": "CRITICAL", "confirmed": True, "subject": "fraud",
        "message": "Fraud probe", "evidence_key": "news", "as_of": None}
WARN = {"id": "ONE_OFF_PROFIT:1", "code": "ONE_OFF_PROFIT", "severity": "WARNING", "confirmed": False, "subject": "profit",
        "message": "Net profit exceeds operating profit", "evidence_key": "fundamental", "as_of": None}
UNCONF = {"id": "LEGAL:1", "code": "LEGAL", "severity": "WARNING", "confirmed": False, "subject": "penalty",
          "message": "x", "evidence_key": "news", "as_of": None}


def analysis(state="FRESH", age=10, flags=(), **view):
    return {"earnings_view": {"data_state": state, "age_days": age, "reporting_period_end": "2026-11-30", **view},
            "red_flags": list(flags)}


def good_review(flag, status="RESOLVED"):
    return {"code": flag["id"], "issue": flag["message"], "evidence": ["news"], "status": status,
            "assessment": f"The {flag['subject']} matter was checked against the filing and found fully explained."}


def review(*items):
    return SimpleNamespace(flag_reviews=list(items), decision="APPROVE")


def test_gate_fresh_no_flags_passes():
    r = evaluate_gate(analysis(), None, VISIBLE)
    assert r["verdict"] == "PASS" and r["data_state"] == "FRESH" and r["reasons"] == []


def test_gate_critical_review_none_with_critical_flag_holds():
    r = evaluate_gate(analysis(flags=[CRIT]), None, VISIBLE)
    assert r["verdict"] == "HOLD" and r["flags"][0]["addressed"] is False and "unresolved" in r["reasons"][0]


def test_gate_critical_review_none_with_warning_only_passes_with_warning():
    r = evaluate_gate(analysis(flags=[WARN]), None, VISIBLE)
    assert r["verdict"] == "PASS" and len(r["warnings"]) == 1


@pytest.mark.parametrize("cr", [None, SimpleNamespace(), SimpleNamespace(flag_reviews=None), SimpleNamespace(flag_reviews="x"),
                                SimpleNamespace(flag_reviews=[None, 5, "s", {}, {"code": None}]), {"flag_reviews": [good_review(CRIT)]}])
def test_gate_malformed_reviews_never_clear_critical(cr):
    r = evaluate_gate(analysis(flags=[CRIT]), cr, VISIBLE)
    assert r["verdict"] == "HOLD"


def test_gate_missing_or_none_missing_analysis_is_insufficient():
    for a in (None, {}, {"earnings_view": None}, {"earnings_view": {}}, {"earnings_view": {"data_state": None}}):
        assert evaluate_gate(a, None, VISIBLE)["verdict"] == "INSUFFICIENT_DATA"


@pytest.mark.parametrize("state", ["BOGUS", "fresh", "Fresh", "", 0, 1, True, ["FRESH"], "FRESH "])
def test_gate_unknown_data_state_is_insufficient_data(state):
    r = evaluate_gate(analysis(state=state), None, VISIBLE)
    assert r["verdict"] == "INSUFFICIENT_DATA" and r["data_state"] == "MISSING"


def test_gate_unhashable_data_state_does_not_crash():
    r = evaluate_gate(analysis(state={"x": 1}), None, VISIBLE)
    assert r["verdict"] == "INSUFFICIENT_DATA"


def test_gate_missing_never_passes_even_with_perfect_reviews():
    r = evaluate_gate(analysis(state="MISSING", flags=[CRIT]), review(good_review(CRIT)), VISIBLE)
    assert r["verdict"] == "INSUFFICIENT_DATA"


def test_gate_stale_with_all_flags_addressed_still_holds():
    r = evaluate_gate(analysis(state="STALE", age=200, flags=[WARN, UNCONF]), review(good_review(WARN), good_review(UNCONF)), VISIBLE)
    assert r["verdict"] == "HOLD" and r["data_state"] == "STALE" and "200 days old" in r["reasons"][0]


def test_gate_fresh_but_over_threshold_age_becomes_stale_boundary():
    assert evaluate_gate(analysis(age=135), None, VISIBLE)["verdict"] == "PASS"
    r = evaluate_gate(analysis(age=136), None, VISIBLE)
    assert r["verdict"] == "HOLD" and r["data_state"] == "STALE"
    assert evaluate_gate(analysis(age=31), None, VISIBLE, stale_after_days=30)["verdict"] == "HOLD"
    assert evaluate_gate(analysis(age=30), None, VISIBLE, stale_after_days=30)["verdict"] == "PASS"


def test_gate_confirmed_critical_resolved_by_perfect_review_still_holds():
    r = evaluate_gate(analysis(flags=[CRIT]), review(good_review(CRIT)), VISIBLE)
    assert r["verdict"] == "HOLD"
    f = r["flags"][0]
    assert f["addressed"] is True and f["status"] == "RESOLVED" and f["rejection_reason"] is None  # review still recorded
    assert "cannot clear" in r["reasons"][0]


def test_gate_confirmed_critical_resolved_with_extra_warning_flags_and_stale_false():
    r = evaluate_gate(analysis(flags=[WARN, CRIT]), review(good_review(WARN), good_review(CRIT)), VISIBLE)
    assert r["verdict"] == "HOLD" and r["warnings"] == []


def test_gate_unconfirmed_critical_resolved_by_review_passes():
    unconfirmed = {**CRIT, "id": "GOVERNANCE:2", "confirmed": False}
    assert evaluate_gate(analysis(flags=[unconfirmed]), review(good_review(unconfirmed)), VISIBLE)["verdict"] == "PASS"


def test_gate_each_critical_flag_needs_its_own_review():
    c2 = {**CRIT, "id": "GOVERNANCE:2"}
    r = evaluate_gate(analysis(flags=[CRIT, c2]), review(good_review(CRIT)), VISIBLE)
    assert r["verdict"] == "HOLD" and len(r["reasons"]) == 2


def test_gate_duplicate_review_entry_cannot_clear_two_flags():
    c2 = {**UNCONF, "id": "LEGAL:2"}
    r = evaluate_gate(analysis(flags=[UNCONF, c2]), review(good_review(UNCONF), good_review(UNCONF)), VISIBLE)
    assert [f["addressed"] for f in r["flags"]] == [True, False]


def test_gate_review_rejections():
    base = good_review(CRIT)
    cases = {
        "evidence": {**base, "evidence": ["secret_key"]},
        "evidence2": {**base, "evidence": []},
        "short": {**base, "assessment": "fraud ok"},
        "generic": {**base, "assessment": "There is no major concerns about the fraud matter at all here ok."},
        "subject": {**base, "assessment": "This looks entirely harmless and has been fully examined by me today."},
    }
    for name, entry in cases.items():
        r = evaluate_gate(analysis(flags=[UNCONF if False else CRIT]), review(entry), VISIBLE)
        assert r["verdict"] == "HOLD" and r["flags"][0]["addressed"] is False, name
    # same rejections on a warning flag record a warning but do not block
    r = evaluate_gate(analysis(flags=[WARN]), review({**good_review(WARN), "evidence": ["nope"]}), VISIBLE)
    assert r["verdict"] == "PASS" and r["warnings"] and r["flags"][0]["status"] == "UNRESOLVED"


def test_gate_status_unresolved_on_perfect_entry_blocks_critical():
    r = evaluate_gate(analysis(flags=[CRIT]), review(good_review(CRIT, "UNRESOLVED")), VISIBLE)
    assert r["verdict"] == "HOLD" and "unresolved" in r["reasons"][0]


def test_gate_review_validation_extras_and_bad_status_are_malformed():
    for entry in ({**good_review(CRIT), "extra": 1}, {**good_review(CRIT), "status": "resolved"}, {**good_review(CRIT), "evidence": "news"},
                  {**good_review(CRIT), "evidence": ["news"] * 5}, {**good_review(CRIT), "assessment": "x" * 301}):
        r = evaluate_gate(analysis(flags=[UNCONF, CRIT]), review(entry), VISIBLE)
        assert r["verdict"] == "HOLD"


def test_gate_empty_visible_set_addresses_nothing():
    r = evaluate_gate(analysis(flags=[CRIT]), review(good_review(CRIT)), set())
    assert r["verdict"] == "HOLD" and r["flags"][0]["addressed"] is False


@pytest.mark.parametrize("age", ["999", NAN, None])
def test_gate_fresh_with_unusable_age_fails_closed(age):
    assert evaluate_gate(analysis(age=age), None, VISIBLE)["verdict"] != "PASS"


def test_gate_non_dict_view_fails_closed():
    assert evaluate_gate({"earnings_view": "FRESH"}, None, VISIBLE)["verdict"] != "PASS"


def test_gate_non_dict_flag_fails_closed():
    assert evaluate_gate(analysis(flags=[None]), None, VISIBLE)["verdict"] != "PASS"


def test_gate_lowercase_critical_severity_cannot_be_cleared():
    flag = {**CRIT, "severity": "critical"}
    assert evaluate_gate(analysis(flags=[flag]), review(good_review(flag)), VISIBLE)["verdict"] == "HOLD"


def test_gate_stale_message_names_statement_and_period():
    r = evaluate_gate(analysis(state="STALE", age=163, reporting_period_end="2026-06-30"), None, VISIBLE)
    assert r["reasons"][0] == "Consolidated quarterly income statement ends 2026-06-30 (163 days old; limit 135)"


def test_gate_stale_without_age_does_not_crash():
    r = evaluate_gate({"earnings_view": {"data_state": "STALE"}}, None, VISIBLE)
    assert r["verdict"] == "HOLD"


def test_gate_negative_age_fresh_passes_documented():
    # SUSPICION: future-dated period (negative age) passes. Spec silent, so only no-crash is asserted.
    assert evaluate_gate(analysis(age=-30), None, VISIBLE)["verdict"] in ("PASS", "HOLD", "INSUFFICIENT_DATA")


def test_gate_threshold_param_wins_over_view_state_for_tightening_only():
    # view says FRESH at 100 days; tightened gate threshold of 90 must block
    assert evaluate_gate(analysis(age=100), None, VISIBLE, stale_after_days=90)["verdict"] == "HOLD"


def test_gate_loosened_threshold_applies_to_stale_view():
    assert evaluate_gate(analysis(state="STALE", age=200), None, VISIBLE, stale_after_days=365)["verdict"] == "PASS"


# ---------------------------------------------------------------- forced_override

def test_forced_override_pass_is_none():
    assert forced_override(SimpleNamespace(decision="APPROVE"), {"verdict": "PASS", "reasons": []}) is None


def test_forced_override_non_pass_forces_hold_and_keeps_original():
    res = evaluate_gate(analysis(flags=[CRIT]), review(good_review(CRIT)), VISIBLE)
    f = forced_override(SimpleNamespace(decision="APPROVE"), res)
    assert f["forced_decision"] == "HOLD" and f["original_decision"] == "APPROVE" and f["forced_role"] == "Critical Review"
    assert "cannot clear" in f["reason"]


@pytest.mark.parametrize("verdict", ["HOLD", "INSUFFICIENT_DATA", "BOGUS", None, ""])
def test_forced_override_any_non_pass_verdict(verdict):
    f = forced_override(None, {"verdict": verdict, "reasons": []})
    assert f["forced_decision"] == "HOLD" and f["original_decision"] is None and f["reason"] == verdict


@pytest.mark.parametrize("original", [None, "APPROVE", {"decision": "APPROVE"}, 5])
def test_forced_override_original_without_decision_attr(original):
    assert forced_override(original, {"verdict": "HOLD", "reasons": ["r1", "r2"]})["reason"] == "r1; r2"


# ---------------------------------------------------------------- GateSettings

def test_gate_settings_bounds_and_types():
    assert GateSettings().stale_after_days == 135
    assert GateSettings(stale_after_days=30).stale_after_days == 30 and GateSettings(stale_after_days=365).stale_after_days == 365
    for bad in (0, -1, 29, 366, 10**9, None, 135.5, "abc", "", True, NAN, float("inf"), [135]):
        with pytest.raises(ValidationError):
            GateSettings(stale_after_days=bad)
    with pytest.raises(ValidationError):
        GateSettings(stale_after_days=135, other=1)
    assert GateSettings(stale_after_days="200").stale_after_days == 200  # lax coercion
    assert GateSettings.model_validate_json('{"stale_after_days": 90}').stale_after_days == 90
    with pytest.raises(ValidationError):
        GateSettings.model_validate_json('{"stale_after_days": 5}')


# ---------------------------------------------------------------- record_verdict / latest_verdict

def result(verdict="HOLD", state="STALE", **kw):
    return {"verdict": verdict, "data_state": state, "reasons": ["r"], "flags": [], **kw}


def rec(conn, symbol="TCS", now=1000, res=None, **kw):
    return record_verdict(conn, symbol=symbol, issuer=kw.pop("issuer", None), result=res or result(), original_reviews=kw.pop("original_reviews", {}),
                          forced=kw.pop("forced", None), threshold_days=135, now=now, **kw)


@pytest.fixture
def conn(tmp_path):
    store = Store(str(tmp_path / "e.db"))
    with store.connect() as c:
        yield c


def test_latest_verdict_unknown_symbol_is_none(conn):
    assert latest_verdict(conn, "NOPE") is None
    rec(conn)
    assert latest_verdict(conn, "") is None and latest_verdict(conn, None) is None


def test_latest_verdict_orders_by_time_then_id(conn):
    rec(conn, now=1000, res=result("PASS", "FRESH"))
    last = rec(conn, now=1000, res=result("HOLD", "STALE"))
    assert latest_verdict(conn, "TCS")["id"] == last and latest_verdict(conn, "TCS")["verdict"] == "HOLD"
    rec(conn, now=2000, res=result("PASS", "FRESH"))
    rec(conn, now=1500, res=result("HOLD", "STALE"))
    assert latest_verdict(conn, "TCS")["verdict"] == "PASS"
    assert latest_verdict(conn, "INFY") is None


def test_record_verdict_expiry_and_roundtrip_hindi_and_forced(conn):
    reasons = ["धोखाधड़ी ✓ \"quoted\""]
    rid = rec(conn, now=5000, res=result(reasons=reasons, flags=[{"id": "G:1"}], warnings=["w"]), forced={"forced_decision": "HOLD"},
              original_reviews={"Critical Review": {"decision": "APPROVE"}}, candidate_id="c1", research_id="r1")
    row_ = latest_verdict(conn, "TCS")
    assert row_["id"] == rid and row_["expires_at"] == 5300 and row_["evaluated_at"] == 5000
    assert json.loads(row_["reasons"]) == reasons and json.loads(row_["forced"]) == {"forced_decision": "HOLD"}
    assert row_["candidate_id"] == "c1" and json.loads(row_["original_reviews"])["Critical Review"]["decision"] == "APPROVE"


def test_record_verdict_defaults_none_fields(conn):
    rec(conn)
    r = latest_verdict(conn, "TCS")
    assert r["forced"] is None and r["warnings"] == "[]" and r["publication_at"] is None and r["issuer"] is None


def test_record_verdict_rejects_invalid_enums(conn):
    import sqlite3
    for bad in (result("MAYBE"), result("PASS", "BOGUS"), result(None), result("pass")):
        with pytest.raises(sqlite3.IntegrityError):
            rec(conn, res=bad)
    with pytest.raises(sqlite3.IntegrityError):
        rec(conn, symbol=None)
    assert latest_verdict(conn, "TCS") is None


def test_record_verdict_missing_keys_raise_not_silently_store(conn):
    for bad in ({"verdict": "HOLD", "data_state": "STALE", "flags": []}, {"verdict": "HOLD", "reasons": [], "flags": []}):
        with pytest.raises(KeyError):
            rec(conn, res=bad)
    with pytest.raises(TypeError):
        rec(conn, res=result(flags=[{1, 2}]))


def test_record_verdict_rejects_pass_with_missing_data(conn):
    with pytest.raises(Exception):
        rec(conn, res=result("PASS", "MISSING"))


def test_latest_verdict_symbol_case_and_whitespace(conn):
    rec(conn, symbol="TCS")
    assert latest_verdict(conn, "tcs") is not None


# ---------------------------------------------------------------- fail-closed round

def _flag_codes(title):
    return [f["code"] for f in red_flags(None, None, tag_news([{"title": title, "kind": "filing"}]))]


def test_keyword_in_middle_of_long_title_is_flagged():
    title = ("x " * 300) + "fraud alleged " + ("y " * 450)
    assert 500 < title.index("fraud") < 700 and len(title) > 1400
    assert "GOVERNANCE" in _flag_codes(title)


def test_long_negated_title_full_scan_is_fast():
    t0 = time.time()
    tag_news([{"title": "no fraud " * 20000}])
    assert time.time() - t0 < 2


@pytest.mark.parametrize("title,flagged", [
    ("no penalty fraud", True),
    ("no profit warning or fraud", True),  # "profit warning" is not a complete keyword phrase
    ("no fraud or penalty", False),
    ("There is no fraud or penalty", False),
    ("no fraud, penalty", True),
    ("no dealers or fraud", True),  # "dealers" only starts with keyword "deal": not a chain link
    ("no bonuses or fraud", True),
    ("Promoter raided with no warning over fraud", True),
    ("no fraud penalty", True),
])
def test_strict_negation_walk(title, flagged):
    assert bool(_flag_codes(title)) is flagged


def test_promoter_drop_when_promoter_series_lacks_newest_shared_period():
    o = ownership_view(holdings(fii=hist(("Sep 2026", 10.0), ("Jun 2026", 9.0)),
                                promoters=hist(("Jun 2026", 45.0), ("Mar 2026", 50.0))))
    p = o["series"]["promoters"]
    assert p["delta_pp"] == -5.0 and p["comparable"] is True
    assert "PROMOTER_STAKE_DOWN" in [f["code"] for f in red_flags(None, o, [])]
