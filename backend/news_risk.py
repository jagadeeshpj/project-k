"""Two-tier news risk holds (spec D2, R1, R2).

CONFIRMED_CRITICAL (official source) never expires and clears only through resolve_critical() with matching newer
official evidence. Media risks are SERIOUS_UNVERIFIED / ORDINARY_UNVERIFIED and are reviewed on a schedule; silence and
unreachable sources never clear them. There is deliberately no manual-acknowledge path in this module.
"""
import json
import re
import sqlite3

from backend.news_classify import OFFICIAL, RISK_KEYWORDS, categories, risk_topic

SCHEMA = """
CREATE TABLE IF NOT EXISTS news_risks (
    id INTEGER PRIMARY KEY, isin TEXT NOT NULL, symbol TEXT,
    tier TEXT NOT NULL CHECK(tier IN ('CONFIRMED_CRITICAL','SERIOUS_UNVERIFIED','ORDINARY_UNVERIFIED','MONITORING','CLEARED')),
    topic TEXT, story_id INTEGER, source_class TEXT, opened_at INTEGER NOT NULL, next_review_at INTEGER,
    review_condition TEXT, cleared_at INTEGER, cleared_by TEXT, escalated_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_news_risks_isin ON news_risks(isin, tier);
CREATE TABLE IF NOT EXISTS news_risk_reviews (
    id INTEGER PRIMARY KEY, risk_id INTEGER NOT NULL, at INTEGER NOT NULL, sources_checked TEXT,
    reachable INTEGER NOT NULL, found TEXT, outcome TEXT NOT NULL
);
"""

DAY = 86400
BLOCKING = ("CONFIRMED_CRITICAL", "SERIOUS_UNVERIFIED", "ORDINARY_UNVERIFIED")
_RANK = {"CLEARED": -1, "MONITORING": 0, "ORDINARY_UNVERIFIED": 1, "SERIOUS_UNVERIFIED": 2, "CONFIRMED_CRITICAL": 3}
SERIOUS_TOPICS = {"fraud", "insolvency", "auditor_resignation", "accounting_irregularity", "regulatory_investigation"}
_MATTER = r"(?:proceedings?|cases?|charges?|complaints?|show[- ]cause(?: notices?)?|notices?|probes?|investigations?|inquiry|enquiry|orders?)"
# C1 (final review): favourable disposals only. dismiss/withdraw/drop must name the matter against the company.
_DISPOSED = (r"\b(?:dispos(?:es|ed|ing)(?: of)?|clos(?:es|ed|ing)|quash\w*|sets? aside|exonerat\w+|no action)\b"
             rf"|\b(?:dismiss\w*|withdr[ae]w\w*|drops?|dropped)\b(?:\W+\w+){{0,3}}?\W+{_MATTER}\b"
             rf"|\b{_MATTER}\b(?:\W+\w+){{0,3}}?\W+(?:dismissed|withdrawn|dropped)\b")
# the company's own appeal/plea lost, or a court refusing/upholding: adverse however the verb reads
_ADVERSE = re.compile(r"\b(?:appeals?|pleas?|petitions?|applications?|writs?|challenges?)\b.*\b(?:dismiss\w*|dispos\w*|reject\w*|refus\w*|declin\w*)"
                      r"|\b(?:dismiss\w*|dispos\w*|reject\w*|refus\w*|declin\w*)\b.*\b(?:appeals?|pleas?|petitions?|applications?|writs?|challenges?)\b"
                      r"|\b(?:refus\w*|declin\w*|reject\w*|upholds?|upheld|no relief|not|turn(?:s|ed)? down)\b", re.I)
# the resolving title must name the risk's own topic, so a show-cause disposal never clears a fraud hold
_EXTRA_NOUN = {"auditor_resignation": "auditors?", "accounting_irregularity": r"audit\w*", "fraud": "frauds?",
               "insolvency": "resolution plan|cirp", "regulatory_investigation": "show-cause|inquiry|enquiry"}
_NOUN = {t: re.compile(r"\b(?:" + "|".join([*map(re.escape, kws), _EXTRA_NOUN[t]]) + ")", re.I) for t, kws in RISK_KEYWORDS.items()}
# topic -> [(accepted categories, regex over the official title)]; evidence must match one rule
RESOLUTION_RULES = {
    "auditor_resignation": [(("governance",), r"\bappoint\w*\b.*\bauditors?\b|\bauditors?\b.*\bappoint\w*")],
    "regulatory_investigation": [(("legal", "governance"), _DISPOSED)],
    "fraud": [(("legal", "governance"), _DISPOSED)],
    "insolvency": [(("legal",), _DISPOSED + r"|resolution plan (?:approved|sanctioned)")],
    "accounting_irregularity": [(("governance",), r"restated|forensic audit.{0,30}(?:concluded|completed|no (?:adverse|irregularit)\w*)|unmodified opinion")],
}
REVIEW_KEEP_S = 90 * DAY


def resolves(topic, title) -> bool:
    """Deterministic: does this official title resolve `topic`? Must be on-topic, favourable and not itself a risk."""
    if not isinstance(title, str) or topic not in _NOUN or risk_topic(title) is not None or _ADVERSE.search(title) \
            or not _NOUN[topic].search(title):
        return False
    cats = set(categories(title))
    return any(cats & set(c) and re.search(p, title, re.I) for c, p in RESOLUTION_RULES.get(topic, ()))


_COND = {
    "CONFIRMED_CRITICAL": "official resolution evidence required; never expires",
    "SERIOUS_UNVERIFIED": "daily review; clears only on official denial or resolution",
    "ORDINARY_UNVERIFIED": "24h review; monitoring only if sources reachable and nothing confirmed",
}


def _conn(store):
    conn = store.connect()
    conn.executescript(SCHEMA)
    return conn


def _tier(topic, source_class):
    if source_class in OFFICIAL:
        return "CONFIRMED_CRITICAL"
    return "SERIOUS_UNVERIFIED" if topic in SERIOUS_TOPICS else "ORDINARY_UNVERIFIED"


def _schedule(tier, now):
    return None if tier == "CONFIRMED_CRITICAL" else now + DAY


def open_risk(store, *, isin, symbol, topic, story_id, source_class, now) -> int:
    if not isin:
        raise ValueError("a news risk needs an ISIN to be enforceable")
    tier = _tier(topic, source_class)
    with _conn(store) as conn:
        conn.execute("BEGIN IMMEDIATE")
        # One row per (issuer, topic): a new topic never overwrites an open one, so each needs its own resolution.
        old = conn.execute("SELECT id,tier FROM news_risks WHERE isin=? AND topic IS ? AND tier!='CLEARED' ORDER BY id DESC LIMIT 1",
                           (isin, topic)).fetchone()
        if old:
            if _RANK[tier] > _RANK[old["tier"]]:
                conn.execute("UPDATE news_risks SET tier=?,story_id=?,source_class=?,next_review_at=?,review_condition=?,escalated_at=? WHERE id=?",
                             (tier, story_id, source_class, _schedule(tier, now), _COND[tier], now, old["id"]))
                store.audit("news_risk_escalated", {"risk_id": old["id"], "isin": isin, "tier": tier}, conn)
            return old["id"]
        rid = conn.execute("INSERT INTO news_risks(isin,symbol,tier,topic,story_id,source_class,opened_at,next_review_at,review_condition)"
                           " VALUES (?,?,?,?,?,?,?,?,?)",
                           (isin, symbol, tier, topic, story_id, source_class, now, _schedule(tier, now), _COND[tier])).lastrowid
        store.audit("news_risk_opened", {"risk_id": rid, "isin": isin, "tier": tier, "topic": topic}, conn)
        return rid


def review_due(store, now, verifier) -> list[dict]:
    done = []
    with _conn(store) as conn:
        due = conn.execute("SELECT * FROM news_risks WHERE tier IN ('SERIOUS_UNVERIFIED','ORDINARY_UNVERIFIED') "
                           "AND next_review_at IS NOT NULL AND next_review_at<=? ORDER BY id", (now,)).fetchall()
        for risk in due:
            try:
                v = verifier(dict(risk)) or {}
                reachable = v.get("reachable") is True
            except Exception as exc:  # a failing verifier is an unreachable check, never a clean one
                v, reachable = {"found": f"verifier error: {type(exc).__name__}"}, False
            tier, cleared_by, nxt = risk["tier"], None, now + DAY
            if not reachable:
                outcome = "sources_unreachable"
            elif v.get("official_confirms") is True:
                tier, nxt, outcome = "CONFIRMED_CRITICAL", None, "escalated"
            elif v.get("official_resolves") is True:
                tier, nxt, cleared_by, outcome = "CLEARED", None, f"evidence:{v.get('ref') or 'official'}", "cleared"
            elif tier == "ORDINARY_UNVERIFIED":
                tier, nxt, outcome = "MONITORING", None, "monitoring"
            else:
                outcome = "no_official_evidence"  # R2: silence does not clear a serious hold
            conn.execute("INSERT INTO news_risk_reviews(risk_id,at,sources_checked,reachable,found,outcome) VALUES (?,?,?,?,?,?)",
                         (risk["id"], now, json.dumps(list(v.get("sources_checked") or [])), int(reachable),
                          str(v.get("found") or "")[:300], outcome))
            conn.execute("UPDATE news_risks SET tier=?,next_review_at=?,review_condition=COALESCE(?,review_condition),"
                         "cleared_at=?,cleared_by=?,escalated_at=CASE WHEN ?='escalated' THEN ? ELSE escalated_at END WHERE id=?",
                         (tier, nxt, _COND.get(tier), now if tier == "CLEARED" else None, cleared_by, outcome, now, risk["id"]))
            store.audit("news_risk_review", {"risk_id": risk["id"], "outcome": outcome}, conn)
            done.append({"risk_id": risk["id"], "outcome": outcome, "tier": tier})
    return done


def resolve_critical(store, risk_id, evidence: dict) -> bool:
    """Clear a risk only on official, newer, topic-matching, same-issuer evidence. Fails closed on anything else."""
    if not isinstance(evidence, dict) or evidence.get("source_class") not in OFFICIAL:
        return False
    title, at = evidence.get("title"), evidence.get("published_at")
    if not isinstance(title, str) or isinstance(at, bool) or not isinstance(at, int):
        return False
    with _conn(store) as conn:
        conn.execute("BEGIN IMMEDIATE")
        risk = conn.execute("SELECT * FROM news_risks WHERE id=? AND tier!='CLEARED'", (risk_id,)).fetchone()
        if not risk or evidence.get("isin") != risk["isin"] or at <= max(risk["opened_at"], risk["escalated_at"] or 0) \
                or not resolves(risk["topic"], title):
            return False
        conn.execute("UPDATE news_risks SET tier='CLEARED',cleared_at=?,cleared_by=?,next_review_at=NULL WHERE id=?",
                     (at, f"evidence:{evidence.get('ref') or evidence.get('source') or 'official'}", risk_id))
        store.audit("news_risk_resolved", {"risk_id": risk_id, "isin": risk["isin"]}, conn)
        return True


def _has(conn, table):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def blocking(conn, symbol, isin) -> dict | None:
    """Open blocking risk for the issuer (ISIN, so NSE and BSE alike), else None. No table means nothing was ever opened."""
    if not _has(conn, "news_risks"):
        return None
    bare = symbol.partition(":")[2] if ":" in symbol else symbol
    isins = {isin} if isin else set()
    for table, col in (("news_story_issuers", "symbol"), ("news_risks", "symbol")):
        if _has(conn, table):
            isins.update(r[0] for r in conn.execute(f"SELECT isin FROM {table} WHERE {col} IN (?,?) AND isin IS NOT NULL", (symbol, bare)))
    marks = ",".join("?" * len(isins)) or "''"
    row = conn.execute(f"SELECT * FROM news_risks WHERE tier IN ({','.join('?' * len(BLOCKING))}) AND (isin IN ({marks}) OR symbol IN (?,?)) "
                       "ORDER BY CASE tier WHEN 'CONFIRMED_CRITICAL' THEN 0 WHEN 'SERIOUS_UNVERIFIED' THEN 1 ELSE 2 END, id LIMIT 1",
                       (*BLOCKING, *isins, symbol, bare)).fetchone()
    return dict(row) if row else None


def try_resolve(store, now, *, max_age=72 * 3600) -> list[dict]:
    """Worker hook: try to clear every open CONFIRMED_CRITICAL. Deterministic; AI, media and manual acks have no path here.

    Candidate evidence = stored items from a registered official source (class taken from the source registry, never
    from the item), matched to the risk's ISIN, published after the risk was opened/escalated, and no older than
    max_age. resolve_critical still re-checks class, issuer, date and topic. Every attempt is recorded in
    news_risk_reviews, so silence leaves the risk open with a documented verification attempt.
    """
    from backend.news_sources import SOURCES  # local: keeps this module importable without the feed registry
    official = [k for k, s in SOURCES.items() if s.source_class in OFFICIAL]
    out = []
    with _conn(store) as conn:
        risks = conn.execute("SELECT * FROM news_risks WHERE tier='CONFIRMED_CRITICAL' ORDER BY id").fetchall()
        found = {}
        for risk in risks:
            found[risk["id"]] = [] if not (_has(conn, "news_items") and _has(conn, "news_item_issuers")) else conn.execute(
                f"SELECT DISTINCT n.* FROM news_items n JOIN news_item_issuers i ON i.item_id=n.id WHERE i.isin=? "
                f"AND n.source IN ({','.join('?' * len(official))}) AND n.published_at>? AND n.published_at<=? AND n.retrieved_at>=? "
                "ORDER BY n.published_at, n.id", (risk["isin"], *official, max(risk["opened_at"], risk["escalated_at"] or 0),
                                                  now, now - max_age)).fetchall()
    for risk in risks:
        for item in found[risk["id"]]:
            ev = {"source_class": SOURCES[item["source"]].source_class, "title": item["title"], "published_at": item["published_at"],
                  "isin": risk["isin"], "ref": item["link"] or item["source"]}
            if resolve_critical(store, risk["id"], ev):
                with _conn(store) as conn:
                    conn.execute("INSERT INTO news_risk_reviews(risk_id,at,sources_checked,reachable,found,outcome) VALUES (?,?,?,?,?,?)",
                                 (risk["id"], now, json.dumps(official), 1, item["title"][:300], "cleared"))
                out.append({"risk_id": risk["id"], "outcome": "cleared"})
                break
        else:
            found_msg = f"{len(found[risk['id']])} candidate item(s), none resolving"
            with _conn(store) as conn:  # minor: an unchanged result is recorded once a day, not every cycle
                last = conn.execute("SELECT at,found,outcome FROM news_risk_reviews WHERE risk_id=? ORDER BY id DESC LIMIT 1",
                                    (risk["id"],)).fetchone()
                if not (last and last["outcome"] == "no_resolving_evidence" and last["found"] == found_msg and now - DAY < last["at"] <= now):
                    conn.execute("INSERT INTO news_risk_reviews(risk_id,at,sources_checked,reachable,found,outcome) VALUES (?,?,?,?,?,?)",
                                 (risk["id"], now, json.dumps(official), 1, found_msg, "no_resolving_evidence"))
            out.append({"risk_id": risk["id"], "outcome": "no_resolving_evidence"})
    return out


def prune_reviews(store, now, *, keep_s=REVIEW_KEEP_S) -> int:
    """Bounded retention: drop reviews older than keep_s only for risks that are CLEARED and were never CRITICAL
    (not official, never escalated, no escalating review). Open risks and CRITICAL history are always kept."""
    with _conn(store) as conn:
        return conn.execute(
            f"DELETE FROM news_risk_reviews WHERE at<? AND risk_id IN (SELECT id FROM news_risks WHERE tier='CLEARED' "
            f"AND source_class NOT IN ({','.join('?' * len(OFFICIAL))}) AND escalated_at IS NULL) "
            "AND risk_id NOT IN (SELECT risk_id FROM news_risk_reviews WHERE outcome='escalated')",
            (now - keep_s, *OFFICIAL)).rowcount
