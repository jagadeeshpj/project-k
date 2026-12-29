"""Story store: groups syndicated copies into one story, feeds matched items into the intelligence ledger."""

from hashlib import sha256
from time import time
from urllib.parse import urlsplit

from backend import intelligence
from backend.news_classify import categories, item_class, risk_topic, sanitize, stance
from backend.news_match import match
from backend.news_sources import SOURCES

SCHEMA = """
CREATE TABLE IF NOT EXISTS news_stories (
    id INTEGER PRIMARY KEY, story_key TEXT UNIQUE, title TEXT, first_seen INTEGER, last_seen INTEGER,
    category TEXT, stance TEXT, stance_basis TEXT, risk_topic TEXT, best_class TEXT
);
CREATE TABLE IF NOT EXISTS news_items (
    id INTEGER PRIMARY KEY, story_id INTEGER, source TEXT, guid TEXT, title TEXT, summary TEXT, link TEXT,
    published_at INTEGER, item_class TEXT, retrieved_at INTEGER, UNIQUE(source, guid)
);
CREATE INDEX IF NOT EXISTS idx_news_items_story ON news_items(story_id);
CREATE TABLE IF NOT EXISTS news_item_issuers (
    item_id INTEGER, symbol TEXT, isin TEXT, PRIMARY KEY(item_id, isin)
);
CREATE INDEX IF NOT EXISTS idx_news_item_issuers_isin ON news_item_issuers(isin);
CREATE TABLE IF NOT EXISTS news_story_issuers (
    story_id INTEGER, symbol TEXT, isin TEXT, PRIMARY KEY(story_id, isin)
);
"""
OFFICIAL = ("exchange_filing", "regulatory", "company_disclosure")
RANK = {c: i for i, c in enumerate((*OFFICIAL, "credible_media", "unverified_allegation", "rumour"))}
WINDOW = 48 * 3600


def _conn(store):
    conn = store.connect()
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    conn.executescript(SCHEMA)
    return conn


def _link(url):
    return intelligence.public_url(url)  # None for anything not a safe public http(s) URL; never fall back to raw


def _find_story(conn, title, link, ts):
    row = conn.execute("SELECT story_id FROM news_items WHERE link=? LIMIT 1", (link,)).fetchone()
    if row:
        return row[0]
    # ponytail: linear scan of the 48 h window, index by token if volume grows
    for story in conn.execute("SELECT id,title FROM news_stories WHERE last_seen>=? ORDER BY last_seen DESC", (ts - WINDOW,)):
        if intelligence.similar_title(story["title"], title):
            return story["id"]
    return None


def store_items(store, source_key, items, index, *, now=None):
    now = int(time()) if now is None else now
    spec = SOURCES[source_key]
    touched, ingest = [], []
    with _conn(store) as conn:
        conn.execute("BEGIN IMMEDIATE")
        for raw in items:
            title, summary = sanitize(raw.title, 300), sanitize(raw.summary, 300)
            link, ts = _link(raw.link), raw.published_at or now
            if conn.execute("SELECT 1 FROM news_items WHERE source=? AND guid=?", (source_key, raw.guid)).fetchone():
                continue
            klass = item_class(spec.source_class, title)
            story = _find_story(conn, title, link, ts)
            if story is None:
                cats, (kind, basis) = categories(title), stance(title)
                story = conn.execute(
                    """INSERT INTO news_stories(story_key,title,first_seen,last_seen,category,stance,stance_basis,risk_topic,best_class)
                       VALUES(?,?,?,?,?,?,?,?,?)""",
                    (sha256(f"{source_key}|{raw.guid}".encode()).hexdigest(), title, now, now,
                     cats[0] if cats else None, kind, basis, risk_topic(title), klass)).lastrowid
            else:
                best = conn.execute("SELECT best_class FROM news_stories WHERE id=?", (story,)).fetchone()[0]
                conn.execute("UPDATE news_stories SET last_seen=?, risk_topic=COALESCE(risk_topic,?), best_class=? WHERE id=?",
                             (now, risk_topic(title), min(klass, best, key=RANK.get), story))
            item_id = conn.execute("INSERT INTO news_items(story_id,source,guid,title,summary,link,published_at,item_class,retrieved_at)"
                         " VALUES(?,?,?,?,?,?,?,?,?)", (story, source_key, raw.guid, title, summary, link, raw.published_at, klass, now)).lastrowid
            issuers = match(index, title, raw.extra)
            for symbol, isin in issuers:
                conn.execute("INSERT OR IGNORE INTO news_item_issuers VALUES (?,?,?)", (item_id, symbol, isin))
                conn.execute("INSERT OR IGNORE INTO news_story_issuers VALUES (?,?,?)", (story, symbol, isin))
            row = conn.execute("SELECT category,stance FROM news_stories WHERE id=?", (story,)).fetchone()
            ingest.append((issuers, title, summary, link, raw, klass, row))
            if story not in touched:
                touched.append(story)
    for issuers, title, summary, link, raw, klass, row in ingest:
        official = klass in OFFICIAL
        host = urlsplit(link).hostname or source_key
        for symbol, isin in issuers:
            intelligence.ingest(store, intelligence.Evidence(
                symbol, row["category"] or ("announcement" if official else "news"), title, source_key,
                source_key if official else host, link, raw.guid, original_url=link, published_at=raw.published_at,
                stance=row["stance"], materiality=70 if official else 40,  # official clears the default 65 floor
                limitation=summary or "Headline only; verify against the primary source.",
                metrics={"independence": "official" if official else "secondary", "item_class": klass},
                verified=official, issuer=isin), now=now, suspect_hold=official)
    return touched


def story_origins(conn, story_id):
    marks = ",".join("?" * len(OFFICIAL))
    return conn.execute(f"SELECT COUNT(DISTINCT source) FROM news_items WHERE story_id=? AND item_class IN ({marks})",
                        (story_id, *OFFICIAL)).fetchone()[0]


def symbol_news(store, symbol, *, hours, limit=15):
    """Per-issuer view: verified, stance and category come only from the items that matched THIS issuer (no cross-issuer leak)."""
    base, now = intelligence.canonical_symbol(symbol), int(time())
    out = []
    with _conn(store) as conn:
        stories = conn.execute(
            """SELECT s.* FROM news_stories s WHERE s.last_seen>=? AND EXISTS (SELECT 1 FROM news_items n
               JOIN news_item_issuers i ON i.item_id=n.id WHERE n.story_id=s.id AND (i.symbol=? OR i.symbol=? OR i.symbol LIKE '%:'||?))
               ORDER BY s.last_seen DESC, s.id DESC LIMIT ?""", (now - hours * 3600, symbol, base, base, limit)).fetchall()
        for st in stories:
            items = conn.execute("SELECT * FROM news_items WHERE story_id=? ORDER BY published_at IS NULL, published_at, id",
                                 (st["id"],)).fetchall()
            mine = conn.execute(
                """SELECT n.id FROM news_items n JOIN news_item_issuers i ON i.item_id=n.id
                   WHERE n.story_id=? AND (i.symbol=? OR i.symbol=? OR i.symbol LIKE '%:'||?)""", (st["id"], symbol, base, base))
            mine = {r[0] for r in mine}
            lead = min((r for r in items if r["id"] in mine), key=lambda r: (RANK[r["item_class"]], r["id"]))
            cats, (kind, basis) = categories(lead["title"]), stance(lead["title"])
            label = lambda r: SOURCES[r["source"]].label
            out.append({"title": lead["title"], "link": lead["link"], "publisher": label(lead),
                        "published_at": lead["published_at"], "item_class": lead["item_class"],
                        "verified": lead["item_class"] in OFFICIAL, "category": cats[0] if cats else None,
                        "stance": kind, "stance_basis": basis, "story_id": st["id"],
                        "also_reported_by": sorted({label(r) for r in items if r["id"] != lead["id"]} - {label(lead)})})
    return out
