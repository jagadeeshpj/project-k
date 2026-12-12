import json
from datetime import date, timedelta

from backend import investor_analysis as ia

TODAY = date(2026, 12, 10)


def row(period, revenue=1000.0, operating=100.0, net=80.0, **extra):
    base = {"period_ending": period, "revenue_cr": revenue, "operating_profit_cr": operating, "net_profit_cr": net,
            "revenue_yoy_pct": 5.0, "earnings_yoy_pct": 3.0, "operating_margin_pct": 10.0, "net_margin_pct": 8.0}
    return {**base, **extra}


def view_at_age(days, **kw):
    return ia.earnings_view([row((TODAY - timedelta(days=days)).isoformat(), **kw)], TODAY)


def holdings(promoters, **others):
    data = [{"category": "promoters", "history": [{"period": p, "value": v} for p, v in promoters]}]
    for name, hist in others.items():
        data.append({"category": name, "history": [{"period": p, "value": v} for p, v in hist]})
    return data


def flag_codes(flags):
    return {f["code"]: f for f in flags}


def test_fresh_quarter():
    v = view_at_age(60)
    assert v["data_state"] == "FRESH" and v["age_days"] == 60
    assert v["publication_at"] is None and v["publication_note"] == "not supplied by source"


def test_stale_quarter():
    assert view_at_age(136)["data_state"] == "STALE"
    assert view_at_age(135)["data_state"] == "FRESH"


def test_missing_quarterly_is_not_zero():
    v = ia.earnings_view([], TODAY)
    assert v["data_state"] == "MISSING" and v["latest"] is None and v["yoy"] == {}
    assert v["ttm"] is None and v["year_ago"] is None


def test_bank_without_operating_line():
    v = view_at_age(60, operating=None, operating_margin_pct=None)
    assert "NO_OPERATING_LINE" in v["flags"]
    assert v["latest"]["operating_margin_pct"] is None


def test_one_off_profit_flag():
    assert "ONE_OFF_PROFIT" in view_at_age(60, net=120.0, operating=100.0)["flags"]


def test_profit_down_needs_year_ago():
    rows = [row("2026-09-30", net=70.0), row("2026-06-30", net=90.0)]
    assert "PROFIT_DOWN_YOY" not in ia.earnings_view(rows, TODAY)["flags"]
    rows.append(row("2025-09-30", net=90.0))
    v = ia.earnings_view(rows, TODAY)
    assert "PROFIT_DOWN_YOY" in v["flags"] and v["year_ago"]["net_profit_cr"] == 90.0


def test_ttm_needs_four_consecutive_quarters():
    rows = [row("2026-09-30"), row("2026-06-30"), row("2026-03-31"), row("2025-12-31")]
    assert ia.earnings_view(rows, TODAY)["ttm"]["net_profit_cr"] == 320.0
    gap = [rows[0], rows[1], rows[2], row("2025-09-30")]
    assert ia.earnings_view(gap, TODAY)["ttm"] is None


def test_ownership_adjacent_quarters_critical():
    o = ia.ownership_view(holdings([("Sep 2026", 50.0), ("Jun 2026", 51.2)]))
    f = flag_codes(ia.red_flags({}, o, []))["PROMOTER_STAKE_DOWN"]
    assert f["severity"] == "CRITICAL" and f["confirmed"] is True and f["subject"] == "promoter"


def test_ownership_non_adjacent_is_warning():
    o = ia.ownership_view(holdings([("Mar 2026", 50.0), ("Sep 2025", 51.2)]))
    f = flag_codes(ia.red_flags({}, o, []))["PROMOTER_STAKE_DOWN"]
    assert f["severity"] == "WARNING" and f["confirmed"] is False


def test_ownership_pledge_and_trend():
    o = ia.ownership_view(holdings([("Sep 2026", 50.0), ("Jun 2026", 50.1)],
                                   pledge_percent=[("Sep 2026", 5.0), ("Jun 2026", 2.0)]))
    assert o["series"]["promoters"]["trend"] == "flat"
    assert flag_codes(ia.red_flags({}, o, []))["PLEDGE_UP"]["severity"] == "CRITICAL"
    plain = ia.ownership_view(holdings([("Sep 2026", 50.0)]))
    assert plain["pledge"]["value"] is None and plain["pledge"]["note"] == "not reported"
    assert not ia.ownership_view(None)["available"]


def test_governance_headline_unconfirmed():
    for kind, severity in (("headline", "WARNING"), ("filing", "CRITICAL")):
        news = ia.tag_news([{"title": "Auditor resigns", "kind": kind}])
        f = flag_codes(ia.red_flags({}, {}, news))["GOVERNANCE"]
        assert f["severity"] == severity and f["subject"] == "auditor resign"


def test_multiple_governance_flags_have_unique_ids():
    news = ia.tag_news([{"title": "Auditor resigns", "kind": "filing"},
                        {"title": "Related party concerns flagged", "kind": "filing"}])
    assert [f["id"] for f in ia.red_flags({}, {}, news) if f["code"] == "GOVERNANCE"] == ["GOVERNANCE:1", "GOVERNANCE:2"]


def test_routine_board_filing_not_flagged():
    news = ia.tag_news([{"title": "Board meeting to consider Q2 results", "kind": "filing"}])
    assert "results" in news[0]["tags"]
    assert not {"governance", "legal"} & set(news[0]["tags"])
    assert ia.red_flags({}, {}, news) == []


def test_default_and_forensic_are_governance():
    news = ia.tag_news([{"title": "Company defaults on NCD interest payment", "kind": "filing"},
                        {"title": "Board orders forensic audit", "kind": "filing"}])
    flags = ia.red_flags({}, {}, news)
    assert [(f["code"], f["severity"], f["subject"]) for f in flags] == [
        ("GOVERNANCE", "CRITICAL", "defaults on"), ("GOVERNANCE", "CRITICAL", "forensic audit")]


def test_negated_legal_and_governance_not_flagged():
    titles = ["No penalty imposed", "No fraud reported during the quarter", "No litigation pending",
              "There is no fraud or penalty", "no fraud nor litigation"]
    news = ia.tag_news([{"title": t, "kind": "filing"} for t in titles])
    assert ia.red_flags({}, {}, news) == []


def test_adverse_filings_with_not_or_notice_number_still_flagged():
    cases = [("Company has not paid penalty levied by SEBI", "LEGAL"),
             ("Company did not disclose fraud", "GOVERNANCE"),
             ("Notice No. 45: penalty imposed on company", "LEGAL"),
             ("Results: no change. Fraud alleged by auditor", "GOVERNANCE")]
    for title, code in cases:
        f = flag_codes(ia.red_flags({}, {}, ia.tag_news([{"title": title, "kind": "filing"}])))
        assert f[code]["severity"] == "CRITICAL", title


def test_court_convened_meeting_not_legal():
    news = ia.tag_news([{"title": "Court convened meeting of shareholders", "kind": "filing"}])
    assert ia.red_flags({}, {}, news) == []


def test_sebi_order_penalty_is_legal_critical():
    news = ia.tag_news([{"title": "SEBI order imposes penalty on company", "kind": "filing"}])
    f = ia.red_flags({}, {}, news)
    assert [(x["code"], x["severity"], x["subject"]) for x in f] == [("LEGAL", "CRITICAL", "sebi order")]


def test_tag_news_defaults():
    n = ia.tag_news([{"title": "Broker downgrade on weak guidance"}, {"title": "Quiet day"}])
    assert n[0]["kind"] == "headline" and "rating" in n[0]["tags"] and n[0]["important"]
    assert n[1]["tags"] == [] and not n[1]["important"]


def test_summary_size():
    rows = [row("2026-09-30", net=500.0, operating=100.0), row("2025-09-30", net=900.0)]
    e = ia.earnings_view(rows, TODAY)
    o = ia.ownership_view(holdings([("Sep 2026", 40.0), ("Jun 2026", 55.0)], pledge=[("Sep 2026", 9.0), ("Jun 2026", 1.0)]))
    news = ia.tag_news([{"title": "Auditor resigns amid SEBI probe and lawsuit " * 5, "kind": "filing"}] * 12)
    s = ia.investor_summary(e, o, news, ia.red_flags(e, o, news))
    assert len(json.dumps(s)) <= 1200 and s["flags"]


def test_distant_negator_does_not_suppress_filing():
    news = ia.tag_news([{"title": "Promoter raided with no warning over fraud", "kind": "filing"}])
    f = flag_codes(ia.red_flags({}, {}, news))
    assert f["GOVERNANCE"]["severity"] == "CRITICAL"


def test_negation_gaps_and_and_still_flag():
    titles = ["Relief? No — fraud probe widens", "Dividend? No! Fraud alleged", "No | Fraud probe", "no\nfraud found",
              "No (fraud) - wait", "no fraud and auditor resigns", "no penalty and fraud alleged", "no fraud and penalty"]
    for t in titles:
        news = ia.tag_news([{"title": t, "kind": "filing"}])
        assert ia.red_flags({}, {}, news), t


def test_huge_ints_do_not_crash():
    big = 10 ** 400
    e = ia.earnings_view([row("2026-09-30", revenue=big, net=big)], TODAY)
    assert e["latest"]["revenue_cr"] is None
    o = ia.ownership_view(holdings([("Sep 2026", big), ("Jun 2026", 50.0)]))
    assert not o["available"] or o["series"]["promoters"]["delta_pp"] is None


def test_duplicate_period_uses_worst_case():
    o = ia.ownership_view(holdings([("Sep 2026", 40), ("Sep 2026", 50), ("Jun 2026", 50)]))
    assert o["series"]["promoters"]["comparable"] is False
    assert o["series"]["promoters"]["values"][0] == 40
    assert "PROMOTER_STAKE_DOWN" in flag_codes(ia.red_flags({}, o, []))
    p = ia.ownership_view(holdings([("Sep 2026", 50.0)], pledge=[("Sep 2026", 3), ("Sep 2026", 9), ("Jun 2026", 5)]))
    assert p["pledge"]["value"] == 9 and p["pledge"]["comparable"] is False


def test_duplicate_label_with_non_numeric_value():
    for bad in (None, "n/a"):
        for order in ([("Sep 2026", bad), ("Sep 2026", 40)], [("Sep 2026", 40), ("Sep 2026", bad)]):
            o = ia.ownership_view(holdings(order + [("Jun 2026", 50)]))
            assert o["series"]["promoters"]["comparable"] is False
            assert "PROMOTER_STAKE_DOWN" in flag_codes(ia.red_flags({}, o, []))
        p = ia.ownership_view(holdings([("Sep 2026", 50)], pledge=[("Sep 2026", bad), ("Sep 2026", 9), ("Jun 2026", 1)]))
        assert p["pledge"]["value"] == 9 and "PLEDGE_UP" in flag_codes(ia.red_flags({}, p, []))


def test_period_labels_normalised():
    o = ia.ownership_view(holdings([("Sep 2026", 50), ("SEP 2026", 40), ("Jun 2026", 50)]))
    assert "PROMOTER_STAKE_DOWN" in flag_codes(ia.red_flags({}, o, []))
    assert o["series"]["promoters"]["values"][0] == 40


def test_rejection_verbs_disable_negation():
    for t in ["Court rejects no-fraud plea", "SEBI rejects plea of no fraud", "SEBI bars promoter without show cause notice",
              "Appeal dismissed: no penalty claim", "HC sets aside no fraud finding"]:
        assert ia.red_flags({}, {}, ia.tag_news([{"title": t, "kind": "filing"}])), t


def test_padded_labels_collapse_both_orders():
    for order in ([("Sep 2026", 40), ("Sep 2026 ", 50)], [("Sep 2026 ", 50), ("Sep 2026", 40)],
                  [(" Sep 2026", 50), ("Sep 2026", 40)]):
        o = ia.ownership_view(holdings(order + [("Jun 2026", 50)]))
        s = o["series"]["promoters"]
        assert s["comparable"] is False and s["values"][0] == 40 and s["delta_pp"] == -10
        assert "PROMOTER_STAKE_DOWN" in flag_codes(ia.red_flags({}, o, []))
    for order in ([("Sep 2026", 9), ("Sep 2026 ", 1)], [("Sep 2026 ", 1), (" Sep 2026", 9)]):
        p = ia.ownership_view(holdings([("Sep 2026", 50)], pledge=order + [("Jun 2026", 1)]))
        assert p["pledge"]["value"] == 9 and p["pledge"]["delta_pp"] == 8
        assert "PLEDGE_UP" in flag_codes(ia.red_flags({}, p, []))


def test_set_aside_variants_and_single_period_entry():
    for t in ["HC set  aside no fraud finding", "HC set-aside no fraud finding", "HC sets-aside no fraud finding"]:
        assert ia.red_flags({}, {}, ia.tag_news([{"title": t, "kind": "filing"}])), t
    o = ia.ownership_view(holdings([("SEP 2026", 40), ("Jun 2026", 50)], fii=[("Sep 2026", 20), ("Jun 2026", 20)]))
    assert o["periods"] == ["Sep 2026", "Jun 2026"]


def test_pledge_only_is_available():
    o = ia.ownership_view([{"category": "pledge", "history": [{"period": "Sep 2026", "value": 3}]}])
    assert o["available"]


def test_available_needs_a_number():
    assert not ia.ownership_view(holdings([("Sep 2026", None)]))["available"]
