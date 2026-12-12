from time import time

import pytest

from backend.core import Store
from backend.intelligence import IntelligenceSettings, events, held, research_evidence
from backend.news_match import build_index
from backend.news_sources import RawItem
from backend.news_store import _conn, store_items, story_origins, symbol_news

NOW = int(time())
INDEX = build_index({"NSE:ACME": {"name": "Acme Industries Limited", "isin": "INE000A01010", "exchange": "NSE"}})


@pytest.fixture
def store(tmp_path):
    return Store(str(tmp_path / "news.db"))


def raw(guid, title, link="https://x.example/a", **extra):
    return RawItem(guid, title, "", link, NOW - 60, extra)


def test_three_syndicated_copies_one_story_zero_official_origins(store):
    title = "Acme Industries faces alleged fraud probe over accounts"
    ids = []
    for src, host in (("livemint", "www.livemint.com"), ("moneycontrol", "www.moneycontrol.com"),
                      ("et_markets", "economictimes.indiatimes.com")):
        ids += store_items(store, src, [raw(src, title, f"https://{host}/s{src}")], INDEX, now=NOW)
    with _conn(store) as conn:
        assert conn.execute("SELECT COUNT(*) FROM news_stories").fetchone()[0] == 1
        assert story_origins(conn, ids[0]) == 0
    news = symbol_news(store, "NSE:ACME", hours=24)
    assert len(news) == 1 and len(news[0]["also_reported_by"]) == 2 and not news[0]["verified"]
    assert not research_evidence(store, "ACME", IntelligenceSettings(materiality=30, min_origins=1,
                                 providers=["livemint", "moneycontrol", "et_markets"]), now=NOW)


def test_official_filing_counts_alone_for_research_evidence(store):
    store_items(store, "bse_announcements", [raw("b1", "Acme Industries wins order worth 500 crore", "https://www.bseindia.com/a/1")],
                INDEX, now=NOW)
    with _conn(store) as conn:
        assert story_origins(conn, 1) == 1
    cfg = IntelligenceSettings(materiality=50, min_origins=2, providers=["bse_announcements"])
    assert research_evidence(store, "ACME", cfg, now=NOW)


def test_media_suspect_word_tags_not_holds(store):
    store_items(store, "livemint", [raw("m1", "Rumoured Acme Industries stake sale buzz", "https://www.livemint.com/1")], INDEX, now=NOW)
    assert not held(store.connect(), "ACME", "INE000A01010")
    assert symbol_news(store, "NSE:ACME", hours=24)[0]["item_class"] == "rumour"
    assert events(store, symbol="ACME")


def test_official_suspect_word_still_holds(store):
    store_items(store, "bse_announcements", [raw("b2", "Acme Industries leaked memo disclosure", "https://www.bseindia.com/a/2")],
                INDEX, now=NOW)
    assert held(store.connect(), "ACME", "INE000A01010")


def test_symbol_news_shape_and_limit_15(store):
    store_items(store, "livemint", [raw(f"g{i}", f"Acme Industries launches product line number{i} alpha{i} beta{i} gamma{i}",
                                        f"https://www.livemint.com/{i}") for i in range(20)], INDEX, now=NOW)
    news = symbol_news(store, "ACME", hours=24)
    assert len(news) == 15
    assert set(news[0]) == {"title", "link", "publisher", "published_at", "item_class", "verified", "category",
                            "stance", "stance_basis", "story_id", "also_reported_by"}


def test_unmatched_story_stored_with_no_issuer(store):
    assert store_items(store, "livemint", [raw("u1", "Unknown Co posts profit")], INDEX, now=NOW)
    with _conn(store) as conn:
        assert conn.execute("SELECT COUNT(*) FROM news_story_issuers").fetchone()[0] == 0


def test_unsafe_link_item_is_skipped(tmp_path):
    from backend import news_store
    assert news_store._link("javascript:alert(1)") is None
    assert news_store._link("http://127.0.0.1/x") is None


def test_default_settings_one_bse_filing_is_enough(store):
    from backend.intelligence import preferences, save_preferences
    save_preferences(store, preferences(store).model_copy(update={"providers": ["upstox_news", "bse_announcements"]}))  # news keys accepted
    store_items(store, "bse_announcements", [raw("d1", "Acme Industries wins order worth 500 crore", "https://www.bseindia.com/a/d1")],
                INDEX, now=NOW)
    assert research_evidence(store, "ACME", preferences(store).model_copy(update={"providers": ["upstox_news"]}), now=NOW)
    assert research_evidence(store, "ACME", IntelligenceSettings(), now=NOW)  # untouched defaults


def test_verified_status_is_per_issuer(store):
    index = build_index({"NSE:ACME": {"name": "Acme Industries Limited", "isin": "INE000A01010", "exchange": "NSE"},
                         "NSE:BETA": {"name": "Beta Corp Limited", "isin": "INE000B01010", "exchange": "NSE"}})
    title = "Acme Industries wins order from Beta Corp Limited worth 500 crore"
    store_items(store, "bse_announcements", [RawItem("f1", title, "", "https://www.bseindia.com/a/f1", NOW - 60, {})], index, now=NOW)
    store_items(store, "livemint", [raw("m1", title + " report", "https://www.livemint.com/m1")], index, now=NOW)
    # the filing names Acme only by title match; Beta is named only in the media copy's own item
    with _conn(store) as conn:
        conn.execute("DELETE FROM news_item_issuers WHERE isin='INE000B01010' AND item_id=(SELECT id FROM news_items WHERE guid='f1')")
        conn.execute("INSERT OR IGNORE INTO news_item_issuers SELECT id,'NSE:BETA','INE000B01010' FROM news_items WHERE guid='m1'")
        conn.execute("DELETE FROM news_item_issuers WHERE isin='INE000A01010' AND item_id=(SELECT id FROM news_items WHERE guid='m1')")
    assert symbol_news(store, "NSE:ACME", hours=24)[0]["verified"] is True
    beta = symbol_news(store, "NSE:BETA", hours=24)
    assert beta and beta[0]["verified"] is False
