import sqlite3

from backend.shortlist_config import ShortlistSettings
from backend.shortlist_triggers import (EvidenceParts, KINDS, Trigger, better_opportunity, deterioration_triggers,
                                        event_triggers, freshness_label, fingerprint, fundamentals_trigger, init,
                                        level_triggers, mark, pending, price_trigger, record, reusable, risk_trigger,
                                        since, volume_trigger)
from backend.shortlist_types import Candidate

S = ShortlistSettings()


def conn():
    c = sqlite3.connect(":memory:")
    init(c)
    return c


def test_replay_is_idempotent():
    ts = [Trigger(f"k{i}", KINDS[i], "AAA", None, None, "r", 50, {}) for i in range(9)]
    c = conn()
    assert len(record(c, ts, now=100)) == 9
    assert record(c, ts, now=200) == []
    assert len(pending(c)) == 9
    mark(c, "k0", "DONE", {"ok": 1})
    assert len(pending(c)) == 8
    assert since(c, "AAA", 50) == 9 and since(c, "AAA", 100) == 0


def test_price_thresholds():
    kw = dict(ref_close=100.0, ref_date="2026-12-10", atr_pct=None, settings=S)
    assert price_trigger("A", "swing", price=102.4, **kw) is None
    t = price_trigger("A", "swing", price=102.6, **kw)
    assert t and t.key == "price:A:2026-12-10:1"
    assert price_trigger("A", "swing", price=102.9, **kw).key == t.key
    assert price_trigger("A", "intraday", price=101.1, **kw)
    assert price_trigger("A", "swing", price=101.5, **{**kw, "atr_pct": 0.7})  # 2*ATR = 1.4


def test_event_classification_official_vs_media():
    rows = [{"id": 1, "symbol": "A", "isin": "I", "category": "news", "score": 60},
            {"id": 2, "symbol": "A", "isin": "I", "category": "news", "item_class": "official", "score": 60},
            {"id": 3, "symbol": "A", "isin": "I", "category": "announcement"},
            {"id": 4, "symbol": "A", "isin": "I", "category": "news", "score": 10}]
    out = event_triggers(rows, source="news", floor=lambda c: 40)
    assert [t.kind for t in out] == ["material_news", "corporate_announcement", "corporate_announcement"]
    assert out[0].key == "news:news:1" and out[1].key == "filing:news:2"


def test_fundamentals_change_new_period():
    rows = [{"period": "Q2", "metric": "eps", "value": 5}]
    assert fundamentals_trigger(symbol="A", isin="I", previous_hash=None, rows=rows, settings=S) is None
    first = fundamentals_trigger(symbol="A", isin="I", previous_hash="old", rows=rows, settings=S)
    assert first and first.kind == "fundamentals_change"
    h = first.detail["hash"]
    assert fundamentals_trigger(symbol="A", isin="I", previous_hash=h, rows=rows, settings=S) is None
    assert risk_trigger(symbol="A", isin="I", previous={"x"}, current={"x"}) is None
    assert risk_trigger(symbol="A", isin="I", previous={"x"}, current={"x", "y"}).kind == "risk_flag"


def test_level_and_deterioration():
    pos = {"id": 7, "symbol": "A", "isin": "I", "entry_price": 100.0, "stop_price": 90.0, "target_price": 120.0}
    near = level_triggers(positions=[pos], plans=[], quotes={"A": {"ltp": 90.8}}, settings=S)
    assert [t.kind for t in near] == ["level_reached"]
    assert level_triggers(positions=[pos], plans=[], quotes={"A": {"ltp": 100}}, settings=S) == []
    d = deterioration_triggers(positions=[pos], quotes={"A": {"ltp": 94.0}}, gate_rows={}, research_labels={}, settings=S)
    assert [t.kind for t in d] == ["portfolio_deterioration"] and d[0].detail["reason"] == "loss"
    assert deterioration_triggers(positions=[pos], quotes={"A": {"ltp": 96.0}}, gate_rows={}, research_labels={}, settings=S) == []
    g = deterioration_triggers(positions=[pos], quotes={"A": {"ltp": 100}}, gate_rows={"A": {"verdict": "HOLD"}},
                               research_labels={}, settings=S)
    assert g[0].detail["reason"] == "gate"
    plan = {"id": 3, "symbol": "B", "entry_low": 50.0, "entry_high": 52.0}
    assert level_triggers(positions=[], plans=[plan], quotes={"B": {"ltp": 51}}, settings=S)


def cand(sym, score, h="swing"):
    return Candidate(h, "K" + sym, sym, None, score, {}, None)


def test_better_opportunity_margin_10():
    held = [cand("H", 50)]
    assert better_opportunity(held=held, candidates=[cand("C", 59)], day="d", settings=S) == []
    t = better_opportunity(held=held, candidates=[cand("C", 60), cand("D", 65)], day="d", settings=S)
    assert len(t) == 1 and t[0].key == "better:H:D:d"


def test_reuse_rules():
    base = dict(symbol="A", horizon="swing", ref_date="d", close_bucket=1, max_story_id=1, max_intel_id=1,
                fundamentals_hash="h", gate_verdict_id=1, risk_hash="r", policy_digest="p")
    fp = fingerprint(EvidenceParts(**base))
    assert fp.startswith("shortlist-evidence:v1:")
    assert fp != fingerprint(EvidenceParts(**{**base, "max_story_id": 2}))
    prior = {"status": "COMPLETE", "fingerprint": fp, "completed_at": 1000, "ref_close": 100.0}
    kw = dict(fingerprint=fp, now=2000, price=101.0, triggers_since=0, horizon="swing", settings=S)
    assert reusable(prior, **kw) == (True, "reused")
    assert reusable(prior, **{**kw, "fingerprint": "x"}) == (False, "evidence changed")
    assert reusable(prior, **{**kw, "now": 1000 + 86401}) == (False, "expired")
    assert reusable(prior, **{**kw, "triggers_since": 1}) == (False, "material trigger")
    assert reusable(prior, **{**kw, "price": 102.6})[0] is False
    assert reusable(prior, **{**kw, "price": 101.1, "horizon": "intraday"})[0] is False
    assert reusable(None, **kw)[0] is False
    assert reusable(prior, **{**kw, "price": None})[0] is False
    assert reusable({**prior, "status": "PARTIAL"}, **kw) == (False, "not complete")
    assert reusable({**prior, "status": "FAILED", "completed_at": None}, **kw)[0] is False
    assert reusable({**prior, "completed_at": None}, **kw) == (False, "completion time unavailable")


def test_trigger_keys_do_not_collide_across_sources():
    row = [{"id": 7, "symbol": "A", "category": "news", "score": 90}]
    a = event_triggers(row, source="intel", floor=lambda c: 40)[0]
    b = event_triggers(row, source="news", floor=lambda c: 40)[0]
    assert a.key != b.key
    c = conn()
    assert len(record(c, [a, b], now=1)) == 2


def test_freshness_stale_when_fingerprint_differs():
    kw = dict(age_s=10, ttl_s=1000, drift_pct=0.0, drift_limit=2.5, trigger_pending=False, blocked=False, available=True)
    assert freshness_label(**kw, fingerprint_match=False) == "STALE"
    assert freshness_label(**kw, fingerprint_match=True) == "FRESH"


def test_freshness_label_boundaries():
    kw = dict(ttl_s=1000, drift_pct=0.0, drift_limit=2.5, trigger_pending=False, blocked=False, available=True)
    assert freshness_label(age_s=500, **kw) == "FRESH"
    assert freshness_label(age_s=510, **kw) == "AGING"
    assert freshness_label(age_s=1010, **kw) == "STALE"
    assert freshness_label(age_s=10, **{**kw, "drift_pct": 3.0}) == "STALE"
    assert freshness_label(age_s=10, **{**kw, "trigger_pending": True}) == "STALE"
    assert freshness_label(age_s=10, **{**kw, "available": False}) == "UNAVAILABLE"
    assert freshness_label(age_s=None, **kw) == "UNAVAILABLE"
    assert freshness_label(age_s=5000, **{**kw, "blocked": True, "available": False}) == "BLOCKED"


def test_fingerprint_ignores_gate_verdict_id_but_tracks_gate_status():
    base = dict(symbol="TCS", horizon="short_term", ref_date="2026-12-24", close_bucket=100, max_story_id=1,
                max_intel_id=2, fundamentals_hash="fh", gate_verdict_id=212, risk_hash=None, policy_digest="p",
                gate_status="PASS")
    assert fingerprint(EvidenceParts(**base)) == fingerprint(EvidenceParts(**{**base, "gate_verdict_id": 216}))
    assert fingerprint(EvidenceParts(**base)) != fingerprint(EvidenceParts(**{**base, "gate_status": "HOLD"}))
    assert fingerprint(EvidenceParts(**base)) != fingerprint(EvidenceParts(**{**base, "gate_status": "INSUFFICIENT_DATA"}))
