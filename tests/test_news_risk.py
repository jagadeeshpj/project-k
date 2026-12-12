import pytest

from backend import news_risk
from backend.core import Store
from backend.intelligence import set_hold
from backend.investor_gate import require_investor_gate
from backend.news_risk import blocking, open_risk, resolve_critical, review_due
from tests.gate_helpers import seed_pass

DAY = 86400
ISIN = "INE002A01018"
T0 = 1_000_000


@pytest.fixture
def store(tmp_path):
    s = Store(str(tmp_path / "risk.db"))
    s.init()
    with s.connect() as conn:
        conn.executescript(news_risk.SCHEMA)
        conn.execute("CREATE TABLE IF NOT EXISTS news_story_issuers (story_id INT, symbol TEXT, isin TEXT, PRIMARY KEY(story_id,isin))")
    return s


def opened(store, source="exchange_filing", topic="auditor_resignation", isin=ISIN, now=T0):
    return open_risk(store, isin=isin, symbol="RELIANCE", topic=topic, story_id=1, source_class=source, now=now)


def tier(store, rid):
    with store.connect() as conn:
        return conn.execute("SELECT * FROM news_risks WHERE id=?", (rid,)).fetchone()


def verdict(**kw):
    base = {"reachable": True, "sources_checked": ["bse"], "official_confirms": False, "official_resolves": False}
    return lambda risk: {**base, **kw}


def test_official_opens_confirmed_never_expires(store):
    rid = opened(store)
    assert tier(store, rid)["tier"] == "CONFIRMED_CRITICAL" and tier(store, rid)["next_review_at"] is None
    assert review_due(store, T0 + 365 * DAY, verdict(official_resolves=True)) == []
    assert tier(store, rid)["tier"] == "CONFIRMED_CRITICAL"


def test_serious_unverified_not_cleared_by_silence(store):
    rid = opened(store, source="credible_media", topic="fraud")
    assert tier(store, rid)["next_review_at"] == T0 + DAY
    for d in range(1, 31):
        assert review_due(store, T0 + d * DAY, verdict())[0]["outcome"] == "no_official_evidence"
    assert tier(store, rid)["tier"] == "SERIOUS_UNVERIFIED"
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM news_risk_reviews WHERE risk_id=?", (rid,)).fetchone()[0] == 30


def test_ordinary_to_monitoring_only_when_reachable(store):
    rid = opened(store, source="credible_media", topic="other")
    review_due(store, T0 + DAY, verdict(reachable=False))
    assert tier(store, rid)["tier"] == "ORDINARY_UNVERIFIED"
    review_due(store, T0 + 2 * DAY, verdict())
    assert tier(store, rid)["tier"] == "MONITORING"


def test_unreachable_review_keeps_hold(store):
    rid = opened(store, source="credible_media", topic="fraud")
    out = review_due(store, T0 + DAY, verdict(reachable=False, official_resolves=True))
    assert out[0]["outcome"] == "sources_unreachable" and tier(store, rid)["tier"] == "SERIOUS_UNVERIFIED"
    assert tier(store, rid)["next_review_at"] == T0 + 2 * DAY
    review_due(store, T0 + 2 * DAY, lambda r: 1 / 0)  # a crashing verifier is not a clean check
    assert tier(store, rid)["tier"] == "SERIOUS_UNVERIFIED"


def test_escalate_on_official_confirmation(store):
    rid = opened(store, source="credible_media", topic="fraud")
    review_due(store, T0 + DAY, verdict(official_confirms=True))
    row = tier(store, rid)
    assert row["tier"] == "CONFIRMED_CRITICAL" and row["next_review_at"] is None
    assert opened(store, source="credible_media", topic="fraud") == rid  # never duplicated nor downgraded
    assert tier(store, rid)["tier"] == "CONFIRMED_CRITICAL"


def test_official_resolves_clears_with_evidence_ref(store):
    rid = opened(store, source="credible_media", topic="fraud")
    review_due(store, T0 + DAY, verdict(official_resolves=True, ref="bse:123"))
    assert tier(store, rid)["tier"] == "CLEARED" and tier(store, rid)["cleared_by"] == "evidence:bse:123"


def test_resolve_critical_requires_matching_official_newer_evidence(store):
    rid = opened(store)
    good = {"source_class": "exchange_filing", "isin": ISIN, "published_at": T0 + 10, "title": "Company appoints new statutory auditor", "ref": "bse:9"}
    assert not resolve_critical(store, rid, {**good, "source_class": "credible_media"})
    assert not resolve_critical(store, rid, {**good, "published_at": T0 - 10})
    assert not resolve_critical(store, rid, {**good, "title": "Company reports quarterly results"})
    assert not resolve_critical(store, rid, {**good, "isin": "INE999Z01011"})
    assert not resolve_critical(store, rid, {**good, "title": "SEBI dismisses probe"})  # wrong topic rule
    assert tier(store, rid)["tier"] == "CONFIRMED_CRITICAL"
    assert resolve_critical(store, rid, good)
    assert tier(store, rid)["cleared_by"] == "evidence:bse:9"


def test_no_manual_clear_function_exists():
    names = [n for n in dir(news_risk) if not n.startswith("_") and callable(getattr(news_risk, n)) and getattr(getattr(news_risk, n), "__module__", "") == "backend.news_risk"]
    # prune_reviews only trims review history; resolves is a pure predicate. Neither touches a risk tier.
    assert sorted(names) == ["blocking", "open_risk", "prune_reviews", "resolve_critical", "resolves", "review_due", "try_resolve"]
    import inspect
    assert "evidence" in inspect.signature(resolve_critical).parameters


def buy(store, symbol, issuer=None, **kw):
    with store.connect() as conn:
        require_investor_gate(conn, symbol, "BUY", protective=kw.pop("protective", False), autonomous=kw.pop("autonomous", False),
                              now=1, issuer=issuer, **kw)


def test_gate_blocks_buy_issuer_wide_nse_and_bse(store):
    opened(store)
    with store.connect() as conn:
        conn.execute("INSERT INTO news_story_issuers VALUES (1,'NSE:RELIANCE',?)", (ISIN,))
    seed_pass(store, "NSE:RELIANCE", issuer=ISIN)
    seed_pass(store, "BSE:500325", issuer=ISIN)
    for sym in ("NSE:RELIANCE", "BSE:500325"):
        with pytest.raises(ValueError, match="News risk: CONFIRMED_CRITICAL .* auditor_resignation"):
            buy(store, sym, issuer=ISIN)
        with pytest.raises(ValueError, match="News risk"):
            buy(store, sym, issuer=None)  # ISIN recovered from the recorded verdict
        with pytest.raises(ValueError, match="News risk"):
            buy(store, sym, issuer=ISIN, autonomous=True)
    seed_pass(store, "NSE:TCS", issuer="INE467B01029")
    buy(store, "NSE:TCS", issuer="INE467B01029")  # other issuers unaffected


def test_gate_allows_protective_sell_with_open_critical(store):
    opened(store)
    with store.connect() as conn:
        require_investor_gate(conn, "NSE:RELIANCE", "SELL", protective=True, autonomous=False, now=1, issuer=ISIN)
        require_investor_gate(conn, "NSE:RELIANCE", "SELL", protective=False, autonomous=False, now=1, issuer=ISIN)
        assert blocking(conn, "NSE:RELIANCE", ISIN)["tier"] == "CONFIRMED_CRITICAL"


def test_cleared_risk_no_longer_blocks(store):
    rid = opened(store, source="credible_media", topic="fraud")
    review_due(store, T0 + DAY, verdict(official_resolves=True))
    seed_pass(store, "NSE:RELIANCE", issuer=ISIN)
    buy(store, "NSE:RELIANCE", issuer=ISIN)
    assert tier(store, rid)["tier"] == "CLEARED"


def test_official_intel_hold_blocks_buy(store):
    seed_pass(store, "NSE:INFY", issuer="INE009A01021")
    set_hold(store, "NSE:INFY", "official filing: leaked memo", issuer="INE009A01021")
    with pytest.raises(ValueError, match="Intelligence hold"):
        buy(store, "NSE:INFY", issuer="INE009A01021")


def test_media_rumour_tag_does_not_block(store):
    seed_pass(store, "NSE:INFY", issuer="INE009A01021")
    buy(store, "NSE:INFY", issuer="INE009A01021")  # a rumour tag is not a risk row: nothing opened, nothing blocks
    rid = opened(store, source="credible_media", topic="other", isin="INE009A01021")
    review_due(store, T0 + DAY, verdict())
    assert tier(store, rid)["tier"] == "MONITORING"
    buy(store, "NSE:INFY", issuer="INE009A01021")  # MONITORING is a tag, not a block


def test_second_topic_gets_own_row_and_own_resolution(store):
    first = opened(store, topic="auditor_resignation")
    second = opened(store, topic="fraud", now=T0 + 5)
    assert first != second
    fix = {"source_class": "exchange_filing", "isin": ISIN, "published_at": T0 + 10,
           "title": "Company appoints new statutory auditor", "ref": "bse:9"}
    assert resolve_critical(store, first, fix)
    with store.connect() as conn:
        assert blocking(conn, "RELIANCE", ISIN)["topic"] == "fraud"  # the fraud risk still blocks


def test_resolution_evidence_must_postdate_escalation(store):
    rid = opened(store, source="credible_media", topic="auditor_resignation")
    review_due(store, T0 + DAY, verdict(official_confirms=True))
    assert tier(store, rid)["tier"] == "CONFIRMED_CRITICAL" and tier(store, rid)["escalated_at"] == T0 + DAY
    stale = {"source_class": "exchange_filing", "isin": ISIN, "published_at": T0 + 10,
             "title": "Company appoints new statutory auditor", "ref": "bse:9"}
    assert not resolve_critical(store, rid, stale)
    assert resolve_critical(store, rid, {**stale, "published_at": T0 + DAY + 10})


def test_intel_hold_uses_issuer_from_latest_verdict(store):
    seed_pass(store, "NSE:INFY", issuer="INE009A01021")
    set_hold(store, "BSE:INFY", "official filing: leaked memo", issuer="INE009A01021")
    with pytest.raises(ValueError, match="Intelligence hold"):
        buy(store, "NSE:INFY")  # no issuer passed: gate must resolve it from the verdict


def _official_item(store, title, published_at, source="sebi", isin=ISIN, retrieved=None):
    from backend.news_store import _conn as sconn
    with sconn(store) as conn:
        item = conn.execute("INSERT INTO news_items(story_id,source,guid,title,summary,link,published_at,item_class,retrieved_at)"
                            " VALUES (1,?,?,?,'','https://www.sebi.gov.in/x',?,?,?)",
                            (source, title, title, published_at, "regulatory" if source == "sebi" else "credible_media",
                             retrieved or published_at)).lastrowid
        conn.execute("INSERT INTO news_item_issuers VALUES (?,?,?)", (item, "NSE:RELIANCE", isin))


def test_try_resolve_clears_critical_on_fresh_official_disposal(store):
    from backend.news_risk import try_resolve
    rid = opened(store, topic="fraud")
    assert try_resolve(store, T0 + 10)[0]["outcome"] == "no_resolving_evidence"  # attempt recorded, stays blocked
    assert tier(store, rid)["tier"] == "CONFIRMED_CRITICAL"
    _official_item(store, "SEBI disposes of fraud proceedings against Reliance", T0 + 100)
    assert try_resolve(store, T0 + 200)[0]["outcome"] == "cleared" and tier(store, rid)["tier"] == "CLEARED"
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM news_risk_reviews WHERE risk_id=?", (rid,)).fetchone()[0] == 2


def test_try_resolve_ignores_media_stale_and_other_issuer(store):
    from backend.news_risk import try_resolve
    rid = opened(store, topic="fraud")
    title = "SEBI disposes of fraud proceedings against Reliance"
    _official_item(store, title, T0 + 100, source="livemint")  # media never clears
    _official_item(store, title + " old", T0 - 5)  # before opening
    _official_item(store, title + " other", T0 + 100, isin="INE999Z01019")
    _official_item(store, title + " stale", T0 + 100, retrieved=T0 + 100)
    assert try_resolve(store, T0 + 100 + 4 * DAY)[0]["outcome"] == "no_resolving_evidence"
    assert tier(store, rid)["tier"] == "CONFIRMED_CRITICAL"  # nothing qualifying so far
    assert try_resolve(store, T0 + 200)[0]["outcome"] == "cleared"  # the in-window official item for this issuer does


def test_cross_venue_hold_checked_with_resolved_issuer(store):
    seed_pass(store, "NSE:RELIANCE", issuer=ISIN, age=10, now=T0)
    seed_pass(store, "BSE:500325", issuer=ISIN, verdict="HOLD", reasons=["weak"], now=T0)
    with pytest.raises(ValueError, match="BSE:500325 is HOLD"):
        buy(store, "NSE:RELIANCE", issuer=None)  # issuer comes from the verdict row, not the argument


ADVERSE = ["SAT dismisses Acme Ltd appeal against SEBI fraud order",  # final-review C1 reproduction
           "SAT dismisses Reliance appeal; SEBI fraud order stands",
           "High Court rejects Reliance plea to quash fraud case",
           "Court refuses to quash fraud proceedings against Reliance",
           "SEBI disposes of show-cause notice against Reliance",  # cross-topic: no fraud noun
           "SEBI dismisses probe"]


@pytest.mark.parametrize("title", ADVERSE)
def test_adverse_or_cross_topic_ruling_never_clears_critical(store, title):  # final-review C1
    from backend.news_risk import try_resolve
    rid = opened(store, topic="fraud")
    ev = {"source_class": "exchange_filing", "isin": ISIN, "published_at": T0 + 10, "title": title, "ref": "bse:1"}
    assert not resolve_critical(store, rid, ev)
    _official_item(store, title, T0 + 100)
    assert try_resolve(store, T0 + 200)[0]["outcome"] == "no_resolving_evidence"
    assert blocking(store.connect(), "RELIANCE", ISIN)["tier"] == "CONFIRMED_CRITICAL"


@pytest.mark.parametrize("title", ["SEBI disposes of fraud proceedings against Reliance",
                                   "SEBI closes fraud investigation against Reliance",
                                   "SAT quashes SEBI fraud order against Reliance"])
def test_favourable_official_resolution_still_clears(store, title):  # final-review C1
    rid = opened(store, topic="fraud")
    assert resolve_critical(store, rid, {"source_class": "regulatory", "isin": ISIN, "published_at": T0 + 10, "title": title})
    assert blocking(store.connect(), "RELIANCE", ISIN) is None


def test_review_retention_keeps_open_and_critical_history(store):  # final-review minor
    from backend.news_risk import prune_reviews, try_resolve
    media = opened(store, source="credible_media", topic="other", isin="INE111A01011")
    review_due(store, T0 + DAY, verdict(official_resolves=True))  # cleared, never critical
    open_media = opened(store, source="credible_media", topic="fraud", isin="INE222A01011")
    review_due(store, T0 + 2 * DAY, verdict())  # still open
    crit = opened(store, topic="fraud")
    for i in range(5):
        try_resolve(store, T0 + 100 + i * 60)  # unchanged result within a day: one row, not five
    _official_item(store, "SEBI disposes of fraud proceedings against Reliance", T0 + 1000)
    assert try_resolve(store, T0 + 2000)[0]["outcome"] == "cleared"
    removed = prune_reviews(store, T0 + 400 * DAY)
    with store.connect() as conn:
        count = dict(conn.execute("SELECT risk_id,COUNT(*) FROM news_risk_reviews GROUP BY risk_id").fetchall())
    assert removed == 1 and media not in count
    assert count[open_media] == 1 and count[crit] == 2
