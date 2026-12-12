"""R4 workflow worker: feeds -> stories -> issuers -> impact -> tracking -> research/re-evaluation -> risk, all journalled.

No network here: `fetch(url, headers) -> (status, headers, body)` is injected. Nothing in this module places an order;
re-evaluation only queues a research review through the existing research queue.
"""
import re
from types import SimpleNamespace

from backend import news_risk, news_sources, news_store, tracking
from backend.activity import publish
from backend.news_classify import OFFICIAL, risk_topic
from backend.news_match import build_index, match
from backend.upstox import MarketError

SCHEMA = """
CREATE TABLE IF NOT EXISTS news_processed (story_id INTEGER PRIMARY KEY, at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS news_story_chain (
    story_id INTEGER NOT NULL, isin TEXT NOT NULL, symbol TEXT, material INTEGER, tracked INTEGER NOT NULL DEFAULT 0,
    research_id TEXT, reeval INTEGER NOT NULL DEFAULT 0, risk_id INTEGER, PRIMARY KEY(story_id, isin)
);
"""
AI_CAP = 10
RADAR_TOP = 20
MATERIAL = frozenset({"contracts", "expansion", "acquisition", "results", "earnings_surprise", "insider", "institutional",
                      "promoter", "deals", "rating", "patent", "governance", "legal"})  # sector/macro stay context only
_HTTP = re.compile(r"HTTP (\d{3})")


def bytes_fetch(download):
    """Adapt intelligence_sources.download(url) -> bytes to the (status, headers, body) shape. Conditional headers are dropped."""
    def fetch(url, headers):
        try:
            return 200, {}, download(url)
        except MarketError as error:
            found = _HTTP.search(str(error))
            return (int(found.group(1)) if found else 599), {}, b""
    return fetch


def _conn(store):
    conn = store.connect()
    conn.executescript(SCHEMA)
    return conn


def _enabled(store, now):
    """Read-only: no table or nothing enabled means the worker is idle and writes nothing."""
    with store.connect() as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='news_feed_state'").fetchone():
            return []
        return [r[0] for r in conn.execute("SELECT source FROM news_feed_state WHERE enabled=1 AND status='VERIFIED' AND (backoff_until IS NULL "
                                           "OR backoff_until<=?) ORDER BY source", (now,)) if r[0] in news_sources.SOURCES]


def _index(market):
    lock = getattr(market, "lock", None)
    def read():
        return {**dict(getattr(market, "catalog", {}) or {}), **dict(getattr(market, "instruments", {}) or {})}
    if lock is None:
        return build_index(read())
    with lock:
        return build_index(read())


def _bare(symbol):
    return symbol.removeprefix("NSE:")


def _emit(store, story_id, symbol, step, message, waiting_for, severity=0):
    with store.connect() as conn:
        publish(conn, "news", "research", severity, message,
                {"story_id": story_id, "symbol": symbol, "step": step, "waiting_for": waiting_for},
                dedupe=f"news:{story_id}:{symbol}:{step}")


def _default_queue(store, symbol, *, now, priority=False):
    """I3 (final review): news research shares the shortlist budget. One row per symbol per IST day goes into
    shortlist_research (so ResearchDispatcher.usage_today counts it) and dispatch_ready applies the daily cap, the U4
    reserves, the outstanding-job cap and Emergency Stop. A row that does not fit stays QUEUED for a later dispatch."""
    from datetime import datetime

    from backend.lifecycle import IST
    from backend.shortlist_config import load_settings
    from backend.shortlist_research import ResearchDispatcher
    try:
        estop = store.setting("emergency_stop") == "true"
    except TypeError:  # setting row absent
        estop = False
    if estop:
        raise ValueError("Emergency Stop is active")
    day = datetime.fromtimestamp(now, IST).strftime("%Y-%m-%d")
    dossier = SimpleNamespace(symbol=symbol, horizon="news", fingerprint=f"news:{day}")
    dispatcher = ResearchDispatcher(store)
    with store.connect() as conn:  # "risk:" = position monitoring, which may use the positions/risk reserves
        dispatcher.enqueue(conn, dossier, trigger_key=f"{'risk:' if priority else ''}news:{symbol}:{now}", now=now)
    dispatcher.dispatch_ready(window="news", cycle_dispatched=0, emergency_stop=estop, settings=load_settings(store), now=now)
    with store.connect() as conn:
        row = conn.execute("SELECT id,research_id FROM shortlist_research WHERE symbol=? AND horizon='news' AND fingerprint=?",
                           (symbol, dossier.fingerprint)).fetchone()
    return row["research_id"] or f"queued:{row['id']}"


def _shortlist(store, market):
    with store.connect() as conn:
        tracked = {r[0] for r in conn.execute("SELECT symbol FROM tracked_instruments")} \
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='tracked_instruments'").fetchone() else set()
        held = {_bare(r[0]) for r in conn.execute("SELECT symbol FROM positions WHERE quantity>0")}
    radar = {_bare(s) for s in list(getattr(market, "instruments", {}) or {})[:RADAR_TOP]}
    return tracked | radar, held


def _process(store, story, issuers, link, shortlisted, positions, queue, queued, now, counts):
    sid, title = story["id"], story["title"]
    category, negative = story["category"], story["stance"] == "negative"
    material = bool(story["risk_topic"]) or category in MATERIAL
    for symbol, isin in issuers:
        bare = _bare(symbol)
        _emit(store, sid, bare, "found", f"News found: {title}", "company matching and impact assessment")
        _emit(store, sid, bare, "assessed",
              f"Impact: {category or 'uncategorised'}, {story['stance']}, {'material' if material else 'not material'}",
              "tracking" if material else "nothing, not material")
        row = {"material": int(material), "tracked": 0, "research": None, "reeval": 0, "risk": None}
        with store.connect() as conn:  # C1: tracking/research run once per (story, issuer); the risk step below runs every cycle
            seen = conn.execute("SELECT * FROM news_story_chain WHERE story_id=? AND isin=?", (sid, isin)).fetchone()
        if seen:
            row.update(tracked=seen["tracked"], research=seen["research_id"], reeval=seen["reeval"])
        on_list = bare in shortlisted or bare in positions  # decided BEFORE news adds the stock to tracking
        if material and not seen:
            reason = f"news: {title} {link or ''}".strip()[:480]
            try:
                with store.connect() as conn:
                    tracking.ensure(conn)
                    # M3: never overwrite a reason the user (or an earlier source) already gave
                    if not conn.execute("SELECT 1 FROM tracked_instruments WHERE symbol=?", (bare.upper(),)).fetchone():
                        tracking.track(conn, bare, reason, "news")
                row["tracked"] = 1
                counts["tracked"] += 1
                _emit(store, sid, bare, "tracked", f"Tracking added: {reason}", "next news or scheduled review")
            except ValueError as error:
                _emit(store, sid, bare, "tracked", f"Tracking skipped: {error}", "a valid exchange symbol")
            wants = on_list
            reeval = bare in positions and negative
            if wants or reeval:
                if bare not in queued and len(queued) >= AI_CAP:
                    _emit(store, sid, bare, "research", "AI research deferred: per-cycle cap reached", "next cycle")
                else:
                    try:
                        if bare not in queued:
                            queued[bare] = queue(store, bare)
                        row["research"], row["reeval"] = queued[bare], int(reeval)
                        counts["research"] += 1
                        _emit(store, sid, bare, "reeval" if reeval else "research",
                              ("Re-evaluation queued for open position (review only, no order)" if reeval
                               else "Targeted specialist research queued"), f"specialist research run {queued[bare]}")
                    except ValueError as error:
                        _emit(store, sid, bare, "research", f"AI research not queued: {error}", "research queue capacity")
            else:
                _emit(store, sid, bare, "research", "No AI research: not shortlisted", "shortlisting (tracked, position or Radar top 20)")
        if story["risk_topic"]:  # idempotent, only escalates
            rid = news_risk.open_risk(store, isin=isin, symbol=bare, topic=story["risk_topic"], story_id=sid,
                                      source_class=story["best_class"], now=now)
            with store.connect() as conn:
                due = conn.execute("SELECT next_review_at,review_condition,tier FROM news_risks WHERE id=?", (rid,)).fetchone()
            row["risk"] = rid
            counts["risks"] += 1
            _emit(store, sid, bare, "risk", f"{due['tier']} risk opened: {story['risk_topic']}",
                  f"{due['review_condition']} (next review {due['next_review_at'] or 'none scheduled'})", 2)
        with store.connect() as conn:
            conn.execute("INSERT OR REPLACE INTO news_story_chain VALUES (?,?,?,?,?,?,?,?)",
                         (sid, isin, bare, row["material"], row["tracked"], row["research"], row["reeval"], row["risk"]))


def run_cycle(store, market, fetch, *, now, queue_research=None):
    sources = _enabled(store, now)
    if not sources:
        return {"sources": {}, "stories": 0, "tracked": 0, "research": 0, "risks": 0}
    index = _index(market)
    shortlisted, positions = _shortlist(store, market)
    queue = queue_research or (lambda st, sym: _default_queue(st, sym, now=now, priority=sym in positions))
    counts, per_source, queued = {"tracked": 0, "research": 0, "risks": 0}, {}, {}
    stories = 0
    for ensure in (_conn, news_store._conn, news_risk._conn):
        ensure(store).close()
    for key in sources:
        try:
            items = news_sources.fetch_new(store, key, fetch)
        except news_sources.FeedUnavailable as error:
            per_source[key] = {"new": 0, "error": str(error)}
            continue
        touched = news_store.store_items(store, key, items, index, now=now)
        per_source[key] = {"new": len(items), "stories": len(touched), "error": None}
        for sid in touched:
            with store.connect() as conn:
                conn.execute("INSERT OR IGNORE INTO news_processed VALUES (?,?)", (sid, now))
                story = conn.execute("SELECT * FROM news_stories WHERE id=?", (sid,)).fetchone()
                link = (conn.execute("SELECT link FROM news_items WHERE story_id=? ORDER BY id LIMIT 1", (sid,)).fetchone() or [None])[0]
                issuers = [(r["symbol"], r["isin"]) for r in conn.execute(
                    "SELECT symbol,isin FROM news_story_issuers WHERE story_id=? ORDER BY symbol", (sid,))]
            stories += 1
            _process(store, story, issuers, link, shortlisted, positions, queue, queued, now, counts)
    return {"sources": per_source, "stories": stories, **counts}


def review_cycle(store, fetch, now, *, market=None):
    """Documented verification attempt per due risk: re-fetch every enabled feed (without marking items seen).
    Reachable only if all enabled feeds answered, so an outage never counts as a clean check (R2)."""
    with store.connect() as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='news_risks'").fetchone():
            return []
        due = conn.execute("SELECT 1 FROM news_risks WHERE tier IN ('SERIOUS_UNVERIFIED','ORDINARY_UNVERIFIED') AND next_review_at<=?",
                           (now,)).fetchone()
    if not due:  # I1 (final review): CRITICAL-only still gets the deterministic official-evidence check
        news_risk.try_resolve(store, now)
        news_risk.prune_reviews(store, now)
        return []
    keys = _enabled(store, now + 10 ** 9)  # a feed in backoff is still enabled: it simply fails the check below
    index = _index(market) if market is not None else build_index({})
    pages, down = {}, []
    for key in keys:
        spec = news_sources.SOURCES[key]
        url = news_sources.feed_state(store, key)["url"] or spec.candidate_url
        try:
            code, _, body = fetch(url, {})
            if code != 200:
                raise ValueError(code)
            pages[key] = news_sources.parse_rss(body, spec)
        except Exception:
            down.append(key)

    def verifier(risk):
        if not keys or down:
            return {"reachable": False, "sources_checked": keys, "found": f"unreachable: {', '.join(down) or 'no source enabled'}"}
        out = {"reachable": True, "sources_checked": keys, "found": "no matching official item", "ref": None}
        if risk["tier"] == "ORDINARY_UNVERIFIED":  # M2: other outlets repeating the story keeps the hold in force
            for key, items in pages.items():
                for item in items:
                    if (news_sources.SOURCES[key].source_class not in OFFICIAL and risk_topic(item.title) == risk["topic"]
                            and risk["isin"] in {i for _, i in match(index, item.title, item.extra)}):
                        return {**out, "reachable": False, "found": f"repeated by {key}: {item.title[:120]}"}
        for key, items in pages.items():
            if news_sources.SOURCES[key].source_class not in OFFICIAL:
                continue
            for item in items:
                if (item.published_at or 0) <= risk["opened_at"] or risk["isin"] not in {i for _, i in match(index, item.title, item.extra)}:
                    continue
                if risk_topic(item.title) == risk["topic"]:
                    return {**out, "official_confirms": True, "found": f"official item: {item.title[:120]}"}
                if news_risk.resolves(risk["topic"], item.title):  # same C1 rule as resolve_critical
                    return {**out, "official_resolves": True, "ref": item.link, "found": f"official item: {item.title[:120]}"}
        return out

    results = news_risk.review_due(store, now, verifier)
    news_risk.try_resolve(store, now)  # review I2: deterministic official-evidence path only
    news_risk.prune_reviews(store, now)
    for r in results:
        with store.connect() as conn:
            row = conn.execute("SELECT symbol,story_id,review_condition,next_review_at FROM news_risks WHERE id=?", (r["risk_id"],)).fetchone()
        _emit(store, row["story_id"], row["symbol"], f"review:{now}", f"Risk review: {r['outcome']} ({r['tier']})",
              f"{row['review_condition']} (next review {row['next_review_at'] or 'none scheduled'})", 1)
    return results
