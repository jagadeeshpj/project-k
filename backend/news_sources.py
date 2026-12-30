"""Indian news source registry, incremental fetch state and verification.

No network here: `fetch(url, headers) -> (status, headers, body)` is injected.
Every URL below is a CANDIDATE: unverified until verify_source() says otherwise.
"""
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

IST = timezone(timedelta(hours=5, minutes=30))


def _parse_pubdate(raw):
    """Parse RSS pubDate strings including official BSE, SEBI, and RBI Indian formats."""
    if not raw:
        return None
    text = " ".join(str(raw).split())
    if not text:
        return None
    # 1. Standard RFC-2822 (assume IST when official Indian feeds omit tzinfo)
    try:
        stamp = parsedate_to_datetime(text)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=IST)
        return int(stamp.timestamp())
    except (ValueError, TypeError, OverflowError):
        pass
    # 2. Official Indian feed formats (BSE: '22-Dec-2026 11:39:09', SEBI: '21 Dec, 2026 +0530')
    for fmt, assume_ist in (
        ("%d-%b-%Y %H:%M:%S", True),
        ("%d-%b-%Y %H:%M", True),
        ("%d %b, %Y %z", False),
        ("%d %b %Y %z", False),
        ("%d %b, %Y %H:%M:%S %z", False),
        ("%d %b, %Y", True),
    ):
        try:
            stamp = datetime.strptime(text, fmt)
            if assume_ist and stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=IST)
            return int(stamp.timestamp())
        except (ValueError, TypeError, OverflowError):
            continue
    return None
from time import time
from urllib import robotparser
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree

SCHEMA = """
CREATE TABLE IF NOT EXISTS news_feed_state (
    source TEXT PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 0, url TEXT,
    status TEXT NOT NULL DEFAULT 'UNVERIFIED', etag TEXT, last_modified TEXT, last_ok_at INTEGER,
    last_error TEXT, newest_item_at INTEGER, backoff_until INTEGER, verified_at INTEGER, verify_report TEXT
);
CREATE TABLE IF NOT EXISTS news_seen (
    source TEXT NOT NULL, guid TEXT NOT NULL, seen_at INTEGER NOT NULL, PRIMARY KEY(source, guid)
);
"""

BACKOFF_SECONDS = 900
STALE_SECONDS = 7 * 86400
FUTURE_SKEW_SECONDS = 300


@dataclass(frozen=True)
class SourceSpec:
    key: str
    label: str
    source_class: str  # exchange_filing | regulatory | company_disclosure | credible_media
    domains: frozenset
    candidate_url: str  # candidate only: never claimed to work
    kind: str = "rss"


@dataclass
class RawItem:
    guid: str
    title: str
    summary: str
    link: str
    published_at: int | None
    extra: dict


class FeedUnavailable(Exception):
    pass


def _spec(key, label, cls, domains, url):
    return SourceSpec(key, label, cls, frozenset(domains), url)


SOURCES = {s.key: s for s in (
    _spec("bse_announcements", "BSE corporate announcements", "exchange_filing", ["www.bseindia.com", "bseindia.com"],
          "https://www.bseindia.com/data/xml/announcements.xml"),
    _spec("sebi", "SEBI press releases", "regulatory", ["www.sebi.gov.in", "sebi.gov.in"],
          "https://www.sebi.gov.in/sebirss.xml"),
    _spec("rbi", "RBI press releases", "regulatory", ["www.rbi.org.in", "rbi.org.in"],
          "https://www.rbi.org.in/pressreleases_rss.xml"),
    _spec("indianexpress", "The Indian Express business", "credible_media",
          ["indianexpress.com", "www.indianexpress.com"], "https://indianexpress.com/section/business/feed/"),
    _spec("et_markets", "Economic Times markets", "credible_media",
          ["economictimes.indiatimes.com", "m.economictimes.com"],
          "https://economictimes.indiatimes.com/markets/rssfeeds/1977021501.cms"),
    _spec("business_standard", "Business Standard markets", "credible_media",
          ["www.business-standard.com", "business-standard.com"],
          "https://www.business-standard.com/rss/markets-106.rss"),
    _spec("livemint", "Mint markets", "credible_media", ["www.livemint.com", "livemint.com"],
          "https://www.livemint.com/rss/markets"),
    # Deprecated: upstream business.xml is stale (newest item 2024-04-23) and Moneycontrol RSS/HTML
    # blocks non-browser clients (Akamai 403 / unparseable HTML). Keep entry disabled by default.
    _spec("moneycontrol", "Moneycontrol business (deprecated - upstream blocked)", "credible_media",
          ["www.moneycontrol.com", "moneycontrol.com"], "https://www.moneycontrol.com/rss/business.xml"),
)}


def _conn(store):
    conn = store.connect()
    conn.executescript(SCHEMA)
    return conn


def _spec_for(source):
    if source not in SOURCES:
        raise KeyError(f"Unknown news source {source}")
    return SOURCES[source]


def feed_state(store, source):
    _spec_for(source)
    with _conn(store) as conn:
        conn.execute("INSERT OR IGNORE INTO news_feed_state(source) VALUES (?)", (source,))
        return dict(conn.execute("SELECT * FROM news_feed_state WHERE source=?", (source,)).fetchone())


def _valid_url(spec, url):
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname not in spec.domains:
        raise ValueError(f"Feed URL must be https on one of {sorted(spec.domains)}")


def set_feed(store, source, *, enabled, url=None):
    spec = _spec_for(source)
    if url is not None:
        _valid_url(spec, url)
    old = feed_state(store, source)
    with _conn(store) as conn:
        conn.execute("UPDATE news_feed_state SET enabled=? WHERE source=?", (int(bool(enabled)), source))
        if url is not None and url != (old["url"] or spec.candidate_url):  # I4: a new URL is a new, unverified feed
            conn.execute("UPDATE news_feed_state SET url=?, status='UNVERIFIED', etag=NULL, last_modified=NULL, "
                         "verified_at=NULL, verify_report=NULL WHERE source=?", (url, source))
            conn.execute("DELETE FROM news_seen WHERE source=?", (source,))


def safe_xml(data):
    """Parse XML with expat, refusing any DOCTYPE/ENTITY declaration in any encoding."""
    from xml.parsers import expat

    def refuse(*_args):
        raise ValueError("Unsupported RSS declarations")

    builder = ElementTree.TreeBuilder()
    parser = expat.ParserCreate()
    parser.StartDoctypeDeclHandler = refuse
    parser.EntityDeclHandler = refuse
    parser.StartElementHandler = builder.start
    parser.EndElementHandler = builder.end
    parser.CharacterDataHandler = builder.data
    try:
        parser.Parse(data, True)
        return builder.close()
    except expat.ExpatError as error:
        raise ValueError(f"Unparseable feed: {error}") from error


def _clean(text, limit=300):
    return " ".join((text or "").split())[:limit]


def parse_rss(data, spec):
    root = safe_xml(data)
    channel = root.find("channel")
    if channel is None:
        raise ValueError("Expected an RSS channel")
    items = []
    for item in channel.findall("item")[:80]:
        link = urljoin(spec.candidate_url, (item.findtext("link") or "").strip())
        title = _clean(item.findtext("title"))
        if not (item.findtext("link") or "").strip() or not title:
            continue
        parts = urlsplit(link)
        if parts.scheme != "https" or parts.hostname not in spec.domains:
            continue
        published = _parse_pubdate(item.findtext("pubDate"))
        if published is not None and published > int(time()) + FUTURE_SKEW_SECONDS:
            published = None  # refuse future-dated items so they cannot poison freshness or VERIFIED state
        extra = {}
        for tag in item:
            name = tag.tag.rsplit("}", 1)[-1]
            if not tag.text:
                continue
            if name in ("scrip_code", "scripcode"):
                extra["scrip_code"] = _clean(tag.text, 100)
            elif name == "category":
                extra["category"] = _clean(tag.text, 100)
        items.append(RawItem((item.findtext("guid") or "").strip() or link, title,
                             _clean(item.findtext("description")), link, published, extra))
    return items


def _fail(store, source, now, error, backoff=BACKOFF_SECONDS):
    with _conn(store) as conn:
        conn.execute("UPDATE news_feed_state SET last_error=?, backoff_until=? WHERE source=?",
                     (error, now + backoff, source))
    raise FeedUnavailable(error)


def fetch_new(store, source, fetch):
    spec = _spec_for(source)
    state = feed_state(store, source)
    headers = {}
    if state["etag"]:
        headers["If-None-Match"] = state["etag"]
    if state["last_modified"]:
        headers["If-Modified-Since"] = state["last_modified"]
    now = int(time())
    try:
        status, reply, body = fetch(state["url"] or spec.candidate_url, headers)
    except Exception as error:
        _fail(store, source, now, f"fetch failed: {type(error).__name__}")
    reply = {str(k).lower(): v for k, v in (reply or {}).items()}
    if status == 304:
        with _conn(store) as conn:
            conn.execute("UPDATE news_feed_state SET last_ok_at=?, last_error=NULL, backoff_until=NULL WHERE source=?",
                         (now, source))
        return []
    if status == 429:
        wait = reply.get("retry-after", "")
        _fail(store, source, now, "HTTP 429", int(wait) if wait.isdigit() else BACKOFF_SECONDS)
    if status != 200:
        _fail(store, source, now, f"HTTP {status}")
    try:
        parsed = parse_rss(body, spec)
    except ValueError as error:
        _fail(store, source, now, str(error))
    fresh = []
    with _conn(store) as conn:
        for item in parsed:
            if conn.execute("INSERT OR IGNORE INTO news_seen VALUES (?,?,?)", (source, item.guid, now)).rowcount:
                fresh.append(item)
        newest = max((i.published_at for i in parsed if i.published_at), default=state["newest_item_at"])
        conn.execute("UPDATE news_feed_state SET etag=?, last_modified=?, last_ok_at=?, last_error=NULL, "
                     "backoff_until=NULL, newest_item_at=? WHERE source=?",
                     (reply.get("etag"), reply.get("last-modified"), now, newest, source))
    return fresh


def verify_source(store, source, fetch, robots_fetch):
    """robots_fetch has the same (url, headers) -> (status, headers, body) shape as fetch."""
    spec = _spec_for(source)
    url = feed_state(store, source)["url"] or spec.candidate_url
    now = int(time())
    report = {"url": url, "checked_at": now, "reachable": None, "robots_allowed": None,
              "http_status": None, "parsed": None, "newest_item_at": None, "age_days": None, "item_count": None}
    status = None
    parts = urlsplit(url)
    try:
        code, _, body = robots_fetch(f"{parts.scheme}://{parts.netloc}/robots.txt", {})
    except Exception:
        code, body = None, b""
    if code == 200:
        rules = robotparser.RobotFileParser()
        rules.parse(body.decode("utf-8", "replace").splitlines())
        report["robots_allowed"] = rules.can_fetch("*", url)
    elif code is not None and 400 <= code < 500:
        report["robots_allowed"] = True  # no robots.txt published
    if report["robots_allowed"] is False:
        status = "FAILED:robots_disallow"
    elif code is None or (code != 200 and not 400 <= code < 500):
        status = "FAILED:robots_unreachable"
    if status is None:
        try:
            code, _, body = fetch(url, {})
        except Exception:
            code, body = None, b""
        report["http_status"] = code
        report["reachable"] = code == 200
        if code != 200:
            status = "FAILED:unreachable"
    if status is None:
        raw_head = (body[:512] if isinstance(body, (bytes, bytearray)) else str(body)[:512].encode("utf-8", "replace")).lstrip().lower()
        if source == "moneycontrol" and (raw_head.startswith(b"<!doctype html") or raw_head.startswith(b"<html")):
            report["parsed"] = False
            report["parse_error"] = "Upstream returned HTML/bot-challenge instead of RSS XML (deprecated source)"
            status = "DISABLED:upstream_blocked"
    if status is None:
        try:
            items = parse_rss(body, spec)
            report.update(parsed=True, item_count=len(items))
        except ValueError as error:
            report["parsed"] = False
            report["parse_error"] = str(error)[:200]
            status = "FAILED:unparseable"
    if status is None:
        dated = [i.published_at for i in items if i.published_at]
        if not dated:
            status = "FAILED:no_dated_items"
        else:
            report["newest_item_at"] = max(dated)
            report["age_days"] = round((now - max(dated)) / 86400, 1)
            status = "FAILED:stale" if now - max(dated) > STALE_SECONDS else "VERIFIED"
    report["status"] = status
    with _conn(store) as conn:
        conn.execute("UPDATE news_feed_state SET status=?, verified_at=?, verify_report=?, newest_item_at=COALESCE(?, newest_item_at) "
                     "WHERE source=?", (status, now, json.dumps(report), report["newest_item_at"], source))
    return report
