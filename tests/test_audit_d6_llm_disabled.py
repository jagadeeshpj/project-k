"""Audit regression tests for D6 (deterministic_five_review nested evidence),
D7 (bounded VersionedEvidenceCache), and D1 (IncrementalIndicators ATR falsy-zero).
"""

import math

from backend.fast_path import (
    IncrementalIndicators,
    VersionedEvidenceCache,
    deterministic_five_review,
)


def _real_evidence_shape(
    *,
    return_pct=1.75,
    relative_volume=1.6,
    bar_volatility_pct=1.4,
    articles=None,
    earnings_state="FRESH",
    red_flags=None,
    include_news=True,
):
    ev = {
        "market": {
            "received": "2026-12-27T09:00:00+00:00",
            "source": "Upstox intraday",
            "quote": 1520.0,
            "bars": [{"close": 1500.0 + i, "volume": 1000} for i in range(8)],
            "indicators": {
                "return_pct": return_pct,
                "bar_volatility_pct": bar_volatility_pct,
                "relative_volume": relative_volume,
                "completed_bars": 20,
            },
        },
        "fundamental": {
            "source": "Upstox reported values",
            "received": "2026-12-27T09:00:00+00:00",
            "ratios": {"pe": 24.5},
            "earnings": {
                "data_state": earnings_state,
                "reporting_period_end": "2026-09-30",
            },
        },
    }
    if include_news:
        ev["news"] = {
            "source": "Verified published disclosures",
            "received": "2026-12-27T09:00:00+00:00",
            "articles": articles if articles is not None else [
                {
                    "title": "INFY reports quarterly results with steady growth",
                    "published_at": "2026-12-26T10:00:00+00:00",
                    "ref": "https://www.nseindia.com/filing/1",
                    "kind": "filing",
                    "tags": ["results"],
                    "important": True,
                }
            ],
        }
    if red_flags is not None:
        ev["red_flags"] = red_flags
    return ev


def test_d6_real_nested_evidence_approves_properly():
    res = deterministic_five_review("INFY", _real_evidence_shape())
    assert res["action"] == "BUY_ELIGIBLE"
    assert res["missing"] == []
    assert all(rep["decision"] == "APPROVE" for rep in res["reports"].values())
    assert res["reports"]["Critical Review"]["unresolved_risks"] == []


def test_d6_missing_news_returns_incomplete():
    res = deterministic_five_review("INFY", _real_evidence_shape(include_news=False))
    assert res["action"] == "INCOMPLETE"
    assert "News" in res["missing"]
    assert res["reports"]["News"]["decision"] == "INCOMPLETE"


def test_d6_unverified_headlines_only_returns_incomplete():
    ev = _real_evidence_shape(
        articles=[{"title": "Rumor mill says stock moving", "kind": "headline", "tags": [], "important": False}]
    )
    res = deterministic_five_review("INFY", ev)
    assert res["action"] == "INCOMPLETE"
    assert "News" in res["missing"]
    assert res["reports"]["News"]["decision"] == "INCOMPLETE"


def test_d6_verified_article_flag_approves():
    ev = _real_evidence_shape(
        articles=[{"title": "NSE announcement: order win", "kind": "headline", "verified": True, "tags": ["deal"], "important": False}]
    )
    res = deterministic_five_review("INFY", ev)
    assert res["action"] == "BUY_ELIGIBLE"
    assert res["reports"]["News"]["decision"] == "APPROVE"


def test_d6_stale_earnings_returns_hold():
    res = deterministic_five_review("INFY", _real_evidence_shape(earnings_state="STALE"))
    assert res["action"] == "HOLD"
    assert res["reports"]["Fundamental Research"]["decision"] == "HOLD"
    assert res["reports"]["Critical Review"]["decision"] == "HOLD"
    assert "fundamental" in res["reports"]["Critical Review"]["unresolved_risks"]


def test_d6_adverse_tags_and_red_flags_reject_news():
    ev_tag = _real_evidence_shape(
        articles=[{"title": "SEBI order imposes penalty", "kind": "filing", "tags": ["legal"], "important": True}]
    )
    res_tag = deterministic_five_review("INFY", ev_tag)
    assert res_tag["action"] == "HOLD"
    assert res_tag["reports"]["News"]["decision"] == "REJECT"

    ev_important_adverse = _real_evidence_shape(
        articles=[{"title": "Auditor resigns citing concerns", "kind": "filing", "tags": [], "important": True}]
    )
    res_imp = deterministic_five_review("INFY", ev_important_adverse)
    assert res_imp["action"] == "HOLD"
    assert res_imp["reports"]["News"]["decision"] == "REJECT"

    ev_flag = _real_evidence_shape(
        red_flags=[{"code": "GOVERNANCE", "severity": "CRITICAL", "confirmed": True, "evidence_key": "news"}]
    )
    res_flag = deterministic_five_review("INFY", ev_flag)
    assert res_flag["action"] == "HOLD"
    assert res_flag["reports"]["News"]["decision"] == "REJECT"


def test_d6_nested_volatility_and_momentum_gates():
    res_high_vol = deterministic_five_review("INFY", _real_evidence_shape(bar_volatility_pct=8.5))
    assert res_high_vol["action"] == "HOLD"
    assert res_high_vol["reports"]["Quantitative"]["decision"] == "HOLD"

    res_neg_ret = deterministic_five_review("INFY", _real_evidence_shape(return_pct=-0.5))
    assert res_neg_ret["action"] == "HOLD"
    assert res_neg_ret["reports"]["Momentum"]["decision"] == "HOLD"


def test_d7_cache_sweeps_expired_and_caps_max_entries():
    cache = VersionedEvidenceCache(max_entries=3)
    cache.put(("A",), 1, ttl_seconds=5.0, source="s", data_version="v1", now=100.0)
    cache.put(("B",), 2, ttl_seconds=50.0, source="s", data_version="v1", now=101.0)
    cache.put(("C",), 3, ttl_seconds=50.0, source="s", data_version="v1", now=102.0)

    # At t=110, ("A",) is expired and should be swept before eviction
    cache.put(("D",), 4, ttl_seconds=50.0, source="s", data_version="v1", now=110.0)
    assert cache.stats()["entries"] == 3
    assert cache.get(("A",), now=110.0) is None
    assert cache.get(("B",), now=110.0).value == 2
    assert cache.get(("C",), now=110.0).value == 3
    assert cache.get(("D",), now=110.0).value == 4

    # Adding ("E",) with nothing expired evicts the oldest entry ("B",)
    cache.put(("E",), 5, ttl_seconds=50.0, source="s", data_version="v1", now=111.0)
    assert cache.stats()["entries"] == 3
    assert cache.get(("B",), now=111.0) is None
    assert cache.get(("C",), now=111.0).value == 3
    assert cache.get(("D",), now=111.0).value == 4
    assert cache.get(("E",), now=111.0).value == 5

    # Default bound is 2048
    assert VersionedEvidenceCache().max_entries == 2048


def test_d1_atr_flat_bar_no_falsy_zero_bug():
    ind = IncrementalIndicators(atr_period=14)
    # Bar 1: completely flat bar -> ATR must initialize to exactly 0.0
    ind.update_bar(100.0, 100.0, 100.0, 1000.0)
    assert ind.atr == 0.0

    # Bar 2: flat bar again -> ATR stays exactly 0.0
    ind.update_bar(100.0, 100.0, 100.0, 1000.0)
    assert ind.atr == 0.0

    # Bar 3: moving bar with TR=2.0 -> Wilder smoothing from 0.0 (NOT falsy-zero jump to 2.0)
    ind.update_bar(102.0, 100.0, 102.0, 1000.0)
    expected = (0.0 * 13 + 2.0) / 14.0
    assert math.isclose(ind.atr, expected, rel_tol=1e-9, abs_tol=1e-12)
