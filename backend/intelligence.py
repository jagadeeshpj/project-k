"""Corporate intelligence ledger, correlation, and information compliance."""

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from hashlib import sha256
import json
import re
from time import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field

CATEGORIES = {
    "announcement": "Corporate announcements", "insider": "Public promoter / director disclosures",
    "institutional": "Institutional ownership", "promoter": "Promoter holdings and pledges",
    "deals": "Bulk and block deals", "contracts": "Government contracts", "results": "Financial results",
    "distress": "Financial deterioration", "volume": "Relative volume", "price": "Abnormal price",
    "accumulation": "Price and volume patterns", "rating": "Credit ratings",
    "governance": "Governance and regulatory", "expansion": "Business outlook and expansion", "sector": "Sector developments",
    "legal": "Court and regulatory records", "patent": "Patents and approvals", "recruitment": "Recruitment",
    "earnings_call": "Earnings calls", "competitor": "Competitors", "trade": "Import / export",
    "macro": "Global economic developments", "news": "Company news",
    "acquisition": "Acquisitions and mergers", "earnings_surprise": "Earnings surprises",
}
SOURCES = {
    "upstox_news": "Upstox instrument news", "upstox_actions": "Upstox corporate actions",
    "upstox_fundamentals": "Upstox quarterly financials and ownership",
    "upstox_market": "Upstox market data", "fed": "Federal Reserve press RSS",
    "pib": "Government of India PIB press RSS", "sec": "SEC EDGAR submissions",
    "world_bank": "World Bank India import and export indicators",
}
ALERT_FLOOR = {"announcement": 50, "upcoming": 55, "news": 40, "contracts": 70, "rating": 75,
               "governance": 80, "distress": 78, "price": 65, "volume": 65, "accumulation": 70,
               "institutional": 65, "promoter": 62, "acquisition": 70, "earnings_surprise": 70}
SYMBOL = re.compile(r"(?:NSE:|BSE:)?[A-Z0-9][A-Z0-9.&_-]{0,48}\Z")
ISIN = re.compile(r"IN[A-Z0-9]{10}\Z")
SUSPECT = re.compile(r"\b(?:leaked?|rumou?r(?:ed|s)?|unverified|embargoed|private e-?mail|"
                     r"confidential|unpublished|stolen|internal memo|non.public)\b", re.I)

SCHEMA = """
CREATE TABLE IF NOT EXISTS intel_events (
    id INTEGER PRIMARY KEY, symbol TEXT NOT NULL, category TEXT NOT NULL, title TEXT NOT NULL,
    anchor TEXT, published_at INTEGER, effective_at INTEGER, materiality INTEGER NOT NULL,
    created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_intel_events_symbol ON intel_events(symbol, updated_at);
CREATE TABLE IF NOT EXISTS intel_evidence (
    fingerprint TEXT PRIMARY KEY, event_id INTEGER NOT NULL REFERENCES intel_events(id) ON DELETE CASCADE,
    source TEXT NOT NULL, origin TEXT NOT NULL, title TEXT NOT NULL, original_url TEXT,
    source_url TEXT NOT NULL, published_at INTEGER, first_public_at INTEGER, retrieved_at INTEGER NOT NULL,
    reliability TEXT NOT NULL, stance TEXT NOT NULL, positive TEXT, negative TEXT, limitation TEXT NOT NULL,
    metrics TEXT NOT NULL, verified INTEGER NOT NULL, materiality INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_intel_evidence_event ON intel_evidence(event_id);
CREATE TABLE IF NOT EXISTS intel_holds (
    issuer TEXT PRIMARY KEY, reason TEXT NOT NULL, created_at INTEGER NOT NULL, cleared_at INTEGER
);
CREATE TABLE IF NOT EXISTS intel_quarantine_seen (fingerprint TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS intel_source_status (
    source TEXT PRIMARY KEY, status TEXT NOT NULL, checked_at INTEGER NOT NULL, count INTEGER NOT NULL,
    error TEXT
);
CREATE TABLE IF NOT EXISTS intel_research (
    event_id INTEGER PRIMARY KEY REFERENCES intel_events(id), requested_at INTEGER NOT NULL
);
"""


class IntelligenceSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = True
    providers: list[str] = Field(default_factory=lambda: [key for key in SOURCES if key != "sec"], max_length=20)
    symbols: list[str] = Field(default_factory=list, max_length=20)
    categories: list[str] = Field(default_factory=lambda: list(CATEGORIES), max_length=30)
    interval_minutes: int = Field(30, ge=5, le=1440)
    market_interval_minutes: int = Field(5, ge=5, le=60)
    materiality: int = Field(65, ge=0, le=100)
    min_origins: int = Field(2, ge=1, le=5)
    freshness_hours: int = Field(72, ge=1, le=168)
    volume_threshold: float = Field(2.5, ge=1.2, le=20, allow_inf_nan=False)
    price_z_threshold: float = Field(3.0, ge=2, le=12, allow_inf_nan=False)
    ownership_delta_pp: float = Field(1.0, ge=.1, le=20, allow_inf_nan=False)
    distress_drop_pct: float = Field(25, ge=5, le=90, allow_inf_nan=False)
    ai_reviews_per_day: int = Field(0, ge=0, le=10)
    sec_contact: str = Field("", max_length=120)


def preferences(store):
    with store.connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key='corporate_intelligence'").fetchone()
    return IntelligenceSettings.model_validate_json(row[0]) if row else IntelligenceSettings()


def save_preferences(store, settings):
    from backend.news_sources import SOURCES as NEWS_SOURCES  # news feed keys are valid provider keys
    if (set(settings.providers) - SOURCES.keys() - NEWS_SOURCES.keys() or set(settings.categories) - CATEGORIES.keys()
            or not all(SYMBOL.fullmatch(symbol) for symbol in settings.symbols)):
        raise ValueError("Unknown source, category or instrument symbol")
    if "sec" in settings.providers and not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", settings.sec_contact):
        raise ValueError("SEC fair access requires an operator contact email")
    for field_name in ("providers", "symbols", "categories"):
        setattr(settings, field_name, list(dict.fromkeys(getattr(settings, field_name))))
    with store.connect() as conn:
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('corporate_intelligence',?)", (settings.model_dump_json(),))
        store.audit("intelligence_settings_applied", {"providers": settings.providers, "enabled": settings.enabled,
                                                      "ai_reviews_per_day": settings.ai_reviews_per_day}, conn)


def canonical_symbol(symbol):
    return symbol.partition(":")[2] if ":" in symbol else symbol


def held(conn, symbol, issuer=None):
    return conn.execute(
        "SELECT 1 FROM intel_holds WHERE cleared_at IS NULL AND issuer IN (?,?) LIMIT 1",
        (canonical_symbol(symbol), issuer or canonical_symbol(symbol)),
    ).fetchone() is not None


def set_hold(store, symbol, reason, issuer=None, fingerprint=None):
    issuer = issuer if issuer and ISIN.fullmatch(issuer) else canonical_symbol(symbol)
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if fingerprint and not conn.execute("INSERT OR IGNORE INTO intel_quarantine_seen VALUES (?)", (fingerprint,)).rowcount:
            return
        prior = conn.execute("SELECT cleared_at FROM intel_holds WHERE issuer=?", (issuer,)).fetchone()
        if prior and prior[0] is None:
            return
        conn.execute("INSERT OR REPLACE INTO intel_holds(issuer,reason,created_at) VALUES (?,?,?)", (issuer, reason, int(time())))
        store.audit("intelligence_hold", {"issuer": issuer, "reason": reason}, conn)


def dismiss_hold(store, issuer):
    with store.connect() as conn:
        row = conn.execute("UPDATE intel_holds SET cleared_at=? WHERE issuer=? AND cleared_at IS NULL", (int(time()), issuer))
        if row.rowcount:
            store.audit("intelligence_hold_dismissed", {"issuer": issuer, "disposition": "Discarded suspect material"}, conn)
        return bool(row.rowcount)


def public_url(value):
    if not isinstance(value, str):
        return None
    try:
        parts = urlsplit(value)
        host = parts.hostname or ""
        if (parts.scheme != "https" or not host or "." not in host or parts.username or parts.password
                or not re.search(r"[a-z]$", host, re.I) or parts.port not in (443, None)
                or host.endswith((".local", ".localhost", ".internal"))
                or any(ord(char) <= 32 for char in value) or "\\" in value):
            return None
    except (ValueError, TypeError):
        return None
    query = [(key, val) for key, val in parse_qsl(parts.query) if not (
        key.lower().startswith(("utm_", "x-amz-")) or key.lower() in
        {"token", "access_token", "key", "api_key", "sig", "signature", "code", "gclid", "fbclid"})]
    return urlunsplit(("https", host.lower(), parts.path or "/", urlencode(query), ""))


@dataclass(frozen=True)
class Evidence:
    symbol: str
    category: str
    title: str
    source: str
    origin: str
    source_url: str
    record_id: str
    original_url: str | None = None
    published_at: int | None = None
    first_public_at: int | None = None
    effective_at: int | None = None
    anchor: str | None = None
    reliability: str = "Provider-reported"
    stance: str = "neutral"
    materiality: int = 50
    positive: str | None = None
    negative: str | None = None
    limitation: str = "Verify the evidence and its materiality in context."
    metrics: dict = field(default_factory=dict)
    verified: bool = True
    issuer: str | None = None


def tokens(title):
    excluded = {"after", "from", "with", "announces", "company", "reports", "the", "for", "and", "has"}
    return set(re.findall(r"[a-z0-9]+", title.lower())) - excluded


def similar_title(first, second):
    left, right = tokens(first), tokens(second)
    digits = lambda values: {token for token in values if token.isdigit()}
    return (left == right and len(left) >= 4) or (len(left & right) >= 5 and digits(left) == digits(right)
                                                and len(left & right) / len(left | right) >= .8)


def ingest(store, evidence, *, now=None, suspect_hold=True):
    now = int(time()) if now is None else now
    identity = sha256(f"{evidence.source}|{evidence.symbol}|{evidence.record_id}".encode()).hexdigest()
    if SUSPECT.search(evidence.title) and suspect_hold:
        if evidence.symbol:
            set_hold(store, evidence.symbol, "Possible confidential or unverified information", evidence.issuer, identity)
        return None
    if evidence.published_at is not None and evidence.published_at > now + 300:
        return None
    original = public_url(evidence.original_url) if evidence.original_url else None
    transport = public_url(evidence.source_url)
    if not transport or (evidence.original_url and not original):
        return None
    topic = canonical_symbol(evidence.symbol)
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        seen = conn.execute("SELECT event_id FROM intel_evidence WHERE fingerprint=?", (identity,)).fetchone()
        if seen:
            return None
        event = None
        if evidence.anchor:
            event = conn.execute("SELECT id FROM intel_events WHERE symbol=? AND category=? AND anchor=?",
                                 (topic, evidence.category, evidence.anchor)).fetchone()
        elif evidence.published_at is not None:
            candidates = conn.execute(
                """SELECT id,title FROM intel_events WHERE symbol=? AND category=? AND anchor IS NULL
                   AND published_at BETWEEN ? AND ? ORDER BY updated_at DESC LIMIT 100""",
                (topic, evidence.category, evidence.published_at - 172800, evidence.published_at + 172800),
            )
            event = next((item for item in candidates if similar_title(item["title"], evidence.title)), None)
        if event is None:
            event_id = conn.execute(
                """INSERT INTO intel_events(symbol,category,title,anchor,published_at,effective_at,materiality,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?)""", (topic, evidence.category, evidence.title, evidence.anchor, evidence.published_at,
                                                 evidence.effective_at, evidence.materiality, now, now)).lastrowid
        else:
            event_id = event["id"]
            conn.execute("UPDATE intel_events SET updated_at=?, materiality=MAX(materiality,?) WHERE id=?",
                         (now, evidence.materiality, event_id))
        conn.execute(
            """INSERT INTO intel_evidence(fingerprint,event_id,source,origin,title,original_url,source_url,published_at,
               first_public_at,retrieved_at,reliability,stance,positive,negative,limitation,metrics,verified,materiality)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (identity, event_id, evidence.source, evidence.origin, evidence.title, original, transport, evidence.published_at,
             evidence.first_public_at, now, evidence.reliability, evidence.stance, evidence.positive, evidence.negative,
             evidence.limitation, json.dumps(evidence.metrics, allow_nan=False), evidence.verified, evidence.materiality),
        )
    return event_id


EVENT_QUERY = """SELECT e.*, COUNT(p.fingerprint) AS evidence_count,
    COUNT(DISTINCT CASE WHEN p.verified=1 AND COALESCE(json_extract(p.metrics,'$.independence'), '')<>'secondary'
        THEN p.origin END) AS origin_count,
    MAX(CASE WHEN p.stance='positive' THEN 1 ELSE 0 END) * MAX(CASE WHEN p.stance='negative' THEN 1 ELSE 0 END) AS conflict
    FROM intel_events e JOIN intel_evidence p ON e.id=p.event_id"""


def events(store, *, category=None, symbol=None, sort="recent", upcoming=False):
    filters, args = [], []
    if category:
        filters.append("e.category=?")
        args.append(category)
    if symbol:
        filters.append("e.symbol=?")
        args.append(canonical_symbol(symbol))
    if upcoming:
        filters.append("e.effective_at>=?")
        local = datetime.now(timezone(timedelta(hours=5, minutes=30)))
        args.append(int(local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()))
    where = " WHERE " + " AND ".join(filters) if filters else ""
    order = ("e.effective_at ASC" if upcoming
             else "(e.symbol = '') ASC, e.materiality DESC, e.updated_at DESC"
             if sort == "score" else "e.published_at IS NULL, e.published_at DESC, e.id DESC")
    with store.connect() as conn:
        return [dict(row) for row in conn.execute(EVENT_QUERY + where + " GROUP BY e.id ORDER BY " + order + " LIMIT 150", args)]


def detail(store, event_id):
    with store.connect() as conn:
        event = conn.execute(EVENT_QUERY + " WHERE e.id=? GROUP BY e.id", (event_id,)).fetchone()
        if not event:
            return None
        items = conn.execute("SELECT * FROM intel_evidence WHERE event_id=? ORDER BY retrieved_at,fingerprint LIMIT 100", (event_id,))
        records = [{**dict(row), "metrics": json.loads(row["metrics"])} for row in items]
        related = []
        anchor = event["published_at"]
        if anchor and event["symbol"] and any(item["verified"] and item["metrics"].get("publication_precision") != "date" for item in records):
            related = [dict(row) for row in conn.execute(
                """SELECT id,title,category,published_at FROM intel_events WHERE symbol=? AND id<>?
                   AND published_at BETWEEN ? AND ? ORDER BY ABS(published_at-?) LIMIT 7""",
                (event["symbol"], event_id, anchor - 86400, anchor + 86400, anchor),
            )]
        return {**dict(event), "evidence": records, "related": related}


def research_evidence(store, symbol, config, *, now=None):
    if not config.enabled:
        return []
    now = int(time()) if now is None else now
    provider_ids = set(config.providers)
    results = []
    for event in events(store, symbol=symbol, sort="score"):
        if event["materiality"] < config.materiality or event["category"] not in config.categories:
            continue
        data = detail(store, event["id"])
        records = [item for item in data["evidence"]
                   if item["verified"] and (item["source"] in provider_ids or item["metrics"].get("independence") == "official") and item["published_at"] is not None
                   and item["metrics"].get("publication_precision") != "date"
                   and 0 <= now - item["published_at"] <= config.freshness_hours * 3600
                   and 0 <= now - item["retrieved_at"] <= config.freshness_hours * 3600]
        origins = len({item["origin"] for item in records if item["metrics"].get("independence") != "secondary"})
        if any(item["metrics"].get("independence") == "official" for item in records):
            origins = max(origins, config.min_origins)  # an official filing is its own primary source
        score = max((item["materiality"] for item in records), default=0)
        if origins >= config.min_origins and score >= config.materiality:
            conflict = {"positive", "negative"} <= {record["stance"] for record in records}
            results.append({"id": event["id"], "category": event["category"], "materiality": score,
                            "conflict": conflict, "origin_count": origins,
                            "items": [{**{key: item[key] for key in ("title", "source", "published_at", "first_public_at",
                                      "retrieved_at", "positive", "negative", "reliability", "limitation")},
                                       "ref": public_url(item.get("original_url") or item.get("source_url"))}
                                      for item in records[:3]]})
        if len(results) >= 3:
            break
    return results


def claim_research(store, event_id, budget):
    if budget <= 0:
        return False
    now = int(time())
    midnight = int(datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        count = conn.execute("SELECT COUNT(*) FROM intel_research WHERE requested_at>=?", (midnight,)).fetchone()[0]
        if count >= budget:
            return False
        return bool(conn.execute("INSERT OR IGNORE INTO intel_research VALUES (?,?)", (event_id, now)).rowcount)
