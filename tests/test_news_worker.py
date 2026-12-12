import json
import threading
from datetime import UTC, datetime
from email.utils import format_datetime
from time import time
from types import SimpleNamespace

import pytest

from backend import news_risk, news_sources
from backend.core import Store
from backend.intelligence import Evidence, held, preferences
from backend.intelligence_sources import IntelligenceWorker
from backend.news_worker import AI_CAP, review_cycle, run_cycle

NOW = int(time())
WORDS = "aster birch cedar dune ember fjord grove harbor ivory jasper kestrel lumen".split()


def listing(words=WORDS):
    return {w.upper(): {"name": f"{w.capitalize()} Industries Limited", "isin": f"INE{i:03d}A01010", "exchange": "NSE",
                        "trading_symbol": w.upper()} for i, w in enumerate(words)}


def market(words=WORDS, radar=()):
    return SimpleNamespace(catalog=listing(words), instruments={s: listing()[s] for s in radar}, lock=threading.RLock())


def rss(*titles, host="www.livemint.com"):
    when = format_datetime(datetime.fromtimestamp(NOW - 60, UTC))
    body = "".join(f"<item><title>{t}</title><link>https://{host}/s{i}</link><guid>g{i}</guid><pubDate>{when}</pubDate></item>"
                   for i, t in enumerate(titles))
    return f'<rss version="2.0"><channel>{body}</channel></rss>'.encode()


def serve(body, calls=None, status=200):
    def fetch(url, headers):
        if calls is not None:
            calls.append(url)
        return status, {}, body
    return fetch


@pytest.fixture
def store(tmp_path):
    s = Store(str(tmp_path / "w.db"))
    s.init()
    return s


def enable(store, key):
    news_sources.set_feed(store, key, enabled=True)
    with store.connect() as conn:
        conn.execute("UPDATE news_feed_state SET status='VERIFIED' WHERE source=?", (key,))


EMPTY = b'<rss version="2.0"><channel></channel></rss>'


def by_host(**pages):
    def fetch(url, headers):
        for host, body in pages.items():
            if host in url:
                return 200, {}, body
        return 404, {}, b""
    return fetch


def recorder():
    runs = []

    def queue(store, symbol):
        runs.append(symbol)
        return f"run-{symbol}"
    queue.runs = runs
    return queue


def events(store):
    with store.connect() as conn:
        return [(r["message"], json.loads(r["metadata"])) for r in conn.execute("SELECT * FROM workstation_events WHERE type='news'")]


def test_cycle_disabled_sources_fetch_nothing(store):
    calls = []
    out = run_cycle(store, market(), serve(rss("x"), calls), now=NOW)
    assert calls == [] and out["sources"] == {}


def test_cycle_chain_tracks_and_queues_research_for_shortlisted_only(store):
    from backend import tracking
    with store.connect() as conn:
        tracking.track(conn, "ASTER", "manual watch")
    enable(store, "livemint")
    queue = recorder()
    out = run_cycle(store, market(), serve(rss("Aster Industries bags order worth 500 crore",
                                               "Birch Industries bags order worth 300 crore")), now=NOW, queue_research=queue)
    assert out["sources"]["livemint"]["new"] == 2 and out["stories"] == 2
    with store.connect() as conn:
        tracked = {r["symbol"]: r["reason"] for r in tracking.list_tracked(conn)}
    assert set(tracked) == {"ASTER", "BIRCH"} and tracked["BIRCH"].startswith("news: Birch Industries bags order")
    assert queue.runs == ["ASTER"]  # BIRCH is material but neither tracked, held nor on Radar
    again = run_cycle(store, market(), serve(rss("Aster Industries bags order worth 500 crore")), now=NOW + 5, queue_research=queue)
    assert again["stories"] == 0 and queue.runs == ["ASTER"]  # processed stories never re-run the chain


def test_cycle_caps_ai_research_per_cycle_10(store):
    enable(store, "livemint")
    titles = [f"{w.capitalize()} Industries bags order worth {i + 2}00 crore" for i, w in enumerate(WORDS)]
    queue = recorder()
    run_cycle(store, market(radar=listing()), serve(rss(*titles)), now=NOW, queue_research=queue)
    assert len(queue.runs) == AI_CAP == 10
    assert any("cap reached" in m for m, _ in events(store))


def test_negative_story_on_open_position_queues_reeval_not_order(store):
    with store.connect() as conn:
        conn.execute("INSERT INTO positions(symbol,quantity,average_price,updated_at) VALUES ('CEDAR', 10, 100, 'x')")
    enable(store, "livemint")
    queue = recorder()
    run_cycle(store, market(), serve(rss("Cedar Industries rating downgraded by Crisil")), now=NOW, queue_research=queue)
    assert queue.runs == ["CEDAR"]
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0
        assert conn.execute("SELECT reeval FROM news_story_chain WHERE symbol='CEDAR'").fetchone()[0] == 1
    assert any(meta["step"] == "reeval" for _, meta in events(store))


def test_activity_events_have_waiting_for(store):
    enable(store, "livemint")
    run_cycle(store, market(), serve(rss("Dune Industries faces alleged fraud probe")), now=NOW, queue_research=recorder())
    got = events(store)
    assert {m["step"] for _, m in got} >= {"found", "assessed", "risk"}
    assert all(m["waiting_for"] for _, m in got)
    assert news_risk.blocking(store.connect(), "DUNE", "INE003A01010")["tier"] == "SERIOUS_UNVERIFIED"


def test_worker_idle_when_all_disabled_no_db_write(store):
    statements, real = [], store.connect

    def connect():
        conn = real()
        conn.set_trace_callback(statements.append)
        return conn
    store.connect = connect
    assert run_cycle(store, market(), serve(rss("x")), now=NOW)["stories"] == 0
    assert review_cycle(store, serve(rss("x")), NOW) == []
    assert not [s for s in statements if s.lstrip().upper().startswith(("BEGIN", "INSERT", "UPDATE", "DELETE", "CREATE", "REPLACE"))]


def test_review_with_feed_down_records_unreachable_and_keeps_hold(store):
    enable(store, "livemint")
    run_cycle(store, market(), serve(rss("Dune Industries faces alleged fraud probe")), now=NOW, queue_research=recorder())
    later = NOW + 2 * 86400
    done = review_cycle(store, serve(b"", status=429), later, market=market())
    assert done and done[0]["outcome"] == "sources_unreachable"
    assert news_risk.blocking(store.connect(), "DUNE", "INE003A01010")


def test_upstox_news_rumour_word_tags_not_holds(store):
    row = Evidence("INFY", "news", "Rumoured Infosys stake sale buzz", "upstox_news", "upstox-newsroom",
                   "https://api.upstox.com/v2/news", "https://example.com/a", original_url="https://example.com/a",
                   published_at=NOW - 60, issuer="INE009A01021", materiality=55)
    cfg = preferences(store).model_copy(update={"categories": ["news"]})
    assert IntelligenceWorker.persist(store, cfg, [row]) == 1
    assert not held(store.connect(), "INFY", "INE009A01021")


def test_official_filing_joining_media_story_escalates_to_critical(store):  # C1
    enable(store, "livemint")
    enable(store, "sebi")
    title = "Dune Industries faces alleged fraud probe"
    run_cycle(store, market(), by_host(livemint=rss(title), sebi=EMPTY), now=NOW,
              queue_research=recorder())
    assert news_risk.blocking(store.connect(), "DUNE", "INE003A01010")["tier"] == "SERIOUS_UNVERIFIED"
    run_cycle(store, market(), by_host(livemint=EMPTY, sebi=rss(title, host="www.sebi.gov.in")), now=NOW + 5,
              queue_research=recorder())
    assert news_risk.blocking(store.connect(), "DUNE", "INE003A01010")["tier"] == "CONFIRMED_CRITICAL"


def test_official_filing_adds_issuer_to_unmatched_media_story_opens_risk(store):  # C1
    enable(store, "livemint")
    enable(store, "sebi")
    title = "Dune Industries faces alleged fraud probe"
    empty = market(words=WORDS[:3])  # media cycle runs before the issuer is listed
    run_cycle(store, empty, by_host(livemint=rss(title), sebi=EMPTY), now=NOW, queue_research=recorder())
    assert not news_risk.blocking(store.connect(), "DUNE", "INE003A01010")
    run_cycle(store, market(), by_host(livemint=EMPTY, sebi=rss(title, host="www.sebi.gov.in")), now=NOW + 5,
              queue_research=recorder())
    assert news_risk.blocking(store.connect(), "DUNE", "INE003A01010")["tier"] == "CONFIRMED_CRITICAL"


def test_unverified_feed_is_never_fetched(store):  # I4
    news_sources.set_feed(store, "livemint", enabled=True)
    calls = []
    assert run_cycle(store, market(), serve(rss("x"), calls), now=NOW)["sources"] == {} and calls == []


def test_news_does_not_overwrite_user_tracking_reason(store):  # M3
    from backend import tracking
    with store.connect() as conn:
        tracking.track(conn, "ASTER", "my own thesis")
    enable(store, "livemint")
    run_cycle(store, market(), serve(rss("Aster Industries bags order worth 500 crore")), now=NOW, queue_research=recorder())
    with store.connect() as conn:
        assert conn.execute("SELECT reason FROM tracked_instruments WHERE symbol='ASTER'").fetchone()[0] == "my own thesis"


def test_ordinary_risk_not_downgraded_when_other_outlet_repeats_story(store):  # M2
    enable(store, "livemint")
    enable(store, "moneycontrol")
    title = "Dune Industries faces alleged fraud probe"
    run_cycle(store, market(), by_host(livemint=rss(title), moneycontrol=EMPTY), now=NOW, queue_research=recorder())
    with store.connect() as conn:
        conn.execute("UPDATE news_risks SET tier='ORDINARY_UNVERIFIED'")
    done = review_cycle(store, by_host(livemint=EMPTY, moneycontrol=rss(title, host="www.moneycontrol.com")),
                        NOW + 2 * 86400, market=market())
    assert done and done[0]["outcome"] != "monitoring"


def test_review_cycle_resolves_when_only_critical_risks_open(store):  # final-review I1
    from backend.news_store import _conn as sconn
    rid = news_risk.open_risk(store, isin="INE003A01010", symbol="DUNE", topic="fraud", story_id=1,
                              source_class="regulatory", now=NOW - 500)
    with sconn(store) as conn:
        item = conn.execute("INSERT INTO news_items(story_id,source,guid,title,summary,link,published_at,item_class,retrieved_at)"
                            " VALUES (1,'sebi','g','SEBI disposes of fraud proceedings against Dune Industries','',"
                            "'https://www.sebi.gov.in/x',?, 'regulatory', ?)", (NOW - 100, NOW - 100)).lastrowid
        conn.execute("INSERT INTO news_item_issuers VALUES (?,?,?)", (item, "NSE:DUNE", "INE003A01010"))
    review_cycle(store, serve(EMPTY), NOW)
    with store.connect() as conn:
        assert conn.execute("SELECT tier FROM news_risks WHERE id=?", (rid,)).fetchone()[0] == "CLEARED"
        assert conn.execute("SELECT outcome FROM news_risk_reviews WHERE risk_id=?", (rid,)).fetchone()[0] == "cleared"


def _research(store):
    with store.connect() as conn:
        runs = conn.execute("SELECT COUNT(*) FROM research_runs").fetchone()[0]
        rows = conn.execute("SELECT trigger_key,state FROM shortlist_research").fetchall() \
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='shortlist_research'").fetchone() else []
    return runs, [tuple(r) for r in rows]


def _news_cycle(store, n=4):
    enable(store, "livemint")
    titles = [f"{w.capitalize()} Industries bags order worth {i + 2}00 crore" for i, w in enumerate(WORDS[:n])]
    return run_cycle(store, market(radar=listing()), serve(rss(*titles)), now=NOW)


def test_news_research_goes_through_shared_dispatcher_caps(store):  # final-review I3
    _news_cycle(store)
    runs, rows = _research(store)
    assert len(rows) == 4 and all(k.startswith("news:") for k, _ in rows)  # counted by ResearchDispatcher.usage_today
    assert runs == 2  # shared outstanding_ai_jobs cap, so the research queue is never flooded


def test_news_research_respects_daily_cap_and_reserves(store):  # final-review I3
    from backend.shortlist_config import ShortlistSettings, save_settings
    save_settings(store, ShortlistSettings(ai_daily_calls=45))  # exactly the U4 reserves: nothing left for news
    _news_cycle(store)
    runs, rows = _research(store)
    assert runs == 0 and rows and all(s == "QUEUED" for _, s in rows)


def test_news_research_refused_under_emergency_stop(store):  # final-review I3
    store.set_setting("emergency_stop", "true")
    _news_cycle(store)
    assert _research(store) == (0, [])
    assert any("Emergency Stop" in m for m, _ in events(store))
