"""Investor gate persistence: settings, schema 15 table and verdict records."""
import json
import math
import re
import sqlite3
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

PASS_TTL_SECONDS = 300

SCHEMA = """
CREATE TABLE IF NOT EXISTS investor_gate_verdicts (
    id INTEGER PRIMARY KEY, symbol TEXT NOT NULL, issuer TEXT,
    verdict TEXT NOT NULL CHECK(verdict IN ('PASS','HOLD','INSUFFICIENT_DATA')),
    data_state TEXT NOT NULL CHECK(data_state IN ('FRESH','STALE','MISSING')),
    threshold_days INTEGER NOT NULL, reporting_period_end TEXT, publication_at TEXT, source_retrieved_at TEXT,
    reasons TEXT NOT NULL, flags TEXT NOT NULL, warnings TEXT NOT NULL DEFAULT '[]', original_reviews TEXT NOT NULL, forced TEXT,
    candidate_id TEXT, research_id TEXT, evaluated_at INTEGER NOT NULL, expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_investor_gate_symbol ON investor_gate_verdicts(symbol, evaluated_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_investor_gate_issuer ON investor_gate_verdicts(issuer, symbol);
"""


class GateSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    stale_after_days: int = Field(135, ge=30, le=365)


def load_gate_settings(store) -> GateSettings:
    with store.connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key='investor_gate'").fetchone()
    return GateSettings.model_validate_json(row[0]) if row else GateSettings()


def save_gate_settings(store, settings: GateSettings) -> None:
    with store.connect() as conn:
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('investor_gate',?)", (settings.model_dump_json(),))
        store.audit("investor_gate_settings_applied", settings.model_dump(), conn)


def _publication_at(data: dict | None) -> str | None:
    """Extract a publication/filing timestamp string when upstream supplies one; otherwise None."""
    if not isinstance(data, dict):
        return None
    for key in ("publication_at", "published_at", "filing_date", "announcement_date"):
        val = data.get(key)
        if val is None:
            continue
        if isinstance(val, str):
            stripped = val.strip()
            if stripped:
                return stripped
        elif isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
            from datetime import datetime, timezone
            return datetime.fromtimestamp(val, tz=timezone.utc).isoformat()
    return None


def record_verdict(conn: sqlite3.Connection, *, symbol: str, issuer: str | None, result: dict, original_reviews: dict,
                   forced: dict | None, threshold_days: int, now: int, candidate_id: str | None = None,
                   research_id: str | None = None) -> int:
    if result["verdict"] == "PASS" and result["data_state"] in ("STALE", "MISSING"):  # unknown states hit the DB CHECK
        raise ValueError(f"Inconsistent verdict: PASS with data_state {result['data_state']}")
    symbol = symbol.strip().upper() if isinstance(symbol, str) else symbol
    return conn.execute(
        """INSERT INTO investor_gate_verdicts(symbol,issuer,verdict,data_state,threshold_days,reporting_period_end,
        publication_at,source_retrieved_at,reasons,flags,warnings,original_reviews,forced,candidate_id,research_id,evaluated_at,expires_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (symbol, issuer, result["verdict"], result["data_state"], threshold_days, result.get("reporting_period_end"),
         _publication_at(result), result.get("source_retrieved_at"), json.dumps(result["reasons"]),
         json.dumps(result["flags"]), json.dumps(result.get("warnings", [])), json.dumps(original_reviews), None if forced is None else json.dumps(forced),
         candidate_id, research_id, now, now + PASS_TTL_SECONDS)).lastrowid


def latest_verdict(conn: sqlite3.Connection, symbol: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM investor_gate_verdicts WHERE symbol=? ORDER BY evaluated_at DESC, id DESC LIMIT 1",
                        (symbol.strip().upper() if isinstance(symbol, str) else symbol,)).fetchone()


def _gate_error(row) -> str:
    reasons = "; ".join(json.loads(row["reasons"])) or row["verdict"]
    return f"Investor gate: {row['symbol']} is {row['verdict']}: {reasons}"


def require_investor_gate(conn: sqlite3.Connection, symbol: str, side: str, *, protective: bool, autonomous: bool, now: int,
                          issuer: str | None = None, candidate_id: str | None = None) -> None:
    """Raise ValueError unless a BUY may proceed. SELLs and protective exits are never gated."""
    if side != "BUY" or protective:
        return
    row = latest_verdict(conn, symbol.upper())
    from backend import intelligence, news_risk  # local: both import modules that import this one
    resolved = issuer or (row["issuer"] if row else None)  # same issuer for every issuer-wide check
    risk = news_risk.blocking(conn, symbol, resolved)
    if risk:
        raise ValueError(f"News risk: {risk['tier']} \u2014 {risk['topic']} (review: {risk['review_condition']})")
    if intelligence.held(conn, symbol, resolved):
        raise ValueError(f"Intelligence hold: {symbol} has an unresolved compliance hold pending review")
    if autonomous and not issuer:
        raise ValueError(f"Investor gate: issuer unknown for {symbol}; autonomous entry refused")
    if autonomous:
        if row is None:
            raise ValueError(f"Investor gate: no verdict recorded for {symbol}")
        if row["verdict"] != "PASS":
            raise ValueError(_gate_error(row))
        if row["expires_at"] <= now:
            raise ValueError(f"Investor gate: PASS for {symbol} expired")
        if candidate_id is not None and row["candidate_id"] != candidate_id:
            raise ValueError(f"Investor gate: PASS for {symbol} belongs to a different candidate")
    elif row is None:  # 2026-12-11 decision: manual BUY with no verdict fails closed too
        raise ValueError(f"Investor gate: No investor analysis on record for {symbol}. Run the analysis before buying.")
    elif row["verdict"] != "PASS":
        raise ValueError(_gate_error(row))
    elif row["expires_at"] <= now:
        raise ValueError(f"Investor gate: PASS for {symbol} expired")
    if resolved:
        for (sym,) in conn.execute("SELECT DISTINCT symbol FROM investor_gate_verdicts WHERE issuer=?", (resolved,)).fetchall():
            if autonomous and sym == row["symbol"]:
                continue  # this candidate's own PASS was validated above
            other = latest_verdict(conn, sym)  # each venue's latest counts; a PASS elsewhere never overrides a HOLD
            if other["verdict"] != "PASS":
                raise ValueError(_gate_error(other))


class FlagReview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(max_length=40)
    issue: str = Field(max_length=200)
    evidence: list[str] = Field(max_length=4)
    assessment: str = Field(max_length=300)
    status: Literal["RESOLVED", "UNRESOLVED"]

    @model_validator(mode="before")
    @classmethod
    def _normalize_id_to_code(cls, value):
        if isinstance(value, dict) and "id" in value and "code" not in value:
            value = dict(value)
            value["code"] = value.pop("id")
        return value


GENERIC_ASSESSMENTS = ("no major concerns", "no major concern", "not significant", "nothing material", "n/a", "looks fine",
                       "no concern", "no concerns", "not a concern")


def _words(text) -> str:
    return " " + " ".join(re.sub(r"[^a-z0-9]+", " ", str(text).lower()).split()) + " "


def _reject_reason(flag, entry, visible):
    if entry is None:
        return "no flag_reviews entry for this flag id"
    if isinstance(entry, str):
        return "malformed entry"
    if not entry.evidence or not set(entry.evidence) <= visible:
        return "evidence empty or not among visible evidence keys"
    if len(" ".join(entry.assessment.split())) < 40:
        return "assessment shorter than 40 characters"
    words = _words(entry.assessment)
    if any(_words(g) in words for g in GENERIC_ASSESSMENTS):
        return "generic assessment"
    subject = str(flag.get("subject") or "").strip().lower()
    if not subject or subject not in " ".join(entry.assessment.lower().split()):
        return "assessment does not mention the flag subject"
    return None


def evaluate_gate(analysis: dict, critical_review, visible: set[str], *, stale_after_days: int = 135) -> dict:
    view = (analysis or {}).get("earnings_view")
    view = view if isinstance(view, dict) else {}  # non-dict view fails closed as MISSING
    state = view.get("data_state") if view.get("data_state") in ("FRESH", "STALE") else "MISSING"
    age = view.get("age_days")
    numeric = isinstance(age, (int, float)) and not isinstance(age, bool) and math.isfinite(age)
    if numeric and age < 0:
        state = "MISSING"  # future-dated period
    elif numeric and state != "MISSING":
        state = "STALE" if age > stale_after_days else "FRESH"  # re-derived: threshold works both ways
    elif state == "FRESH":
        state = "MISSING"  # FRESH needs a known age
    limit = stale_after_days
    reasons, warnings, flags = [], [], []
    entries = []  # (code, parsed FlagReview or "malformed"); invalid entries never address anything
    raw = getattr(critical_review, "flag_reviews", None)
    for item in raw if isinstance(raw, list) else []:
        try:
            parsed = FlagReview.model_validate(item)
            entries.append([parsed.code, parsed])
        except Exception:
            entries.append([item.get("code") if isinstance(item, dict) else None, "malformed"])
    raw_flags = (analysis or {}).get("red_flags")  # missing / non-list fails closed below; [] is valid
    for flag in raw_flags if isinstance(raw_flags, list) else [None]:
        if not isinstance(flag, dict) or not isinstance(flag.get("confirmed"), bool):
            # malformed flag (or non-bool confirmed) fails closed as a confirmed, unresolved CRITICAL
            orig = flag.get("id") if isinstance(flag, dict) else None
            flag = {"id": "MALFORMED", "severity": "CRITICAL", "confirmed": True,
                    "subject": f"malformed flag {orig}" if orig else "malformed flag",
                    "message": "malformed red flag entry"}
        flag = {**flag, "severity": "WARNING" if flag.get("severity") == "WARNING" else "CRITICAL"}  # only exact WARNING downgrades
        fid = flag.get("id")
        entry = next((e for e in entries if e[0] == fid and e[1] is not None), None)
        if entry is not None:
            entry[1], found = None, entry[1]  # each entry is consumed by its first match only
        else:
            found = None
        rejection = _reject_reason(flag, "malformed entry" if found == "malformed" else found, visible)
        addressed = rejection is None
        status = found.status if addressed else "UNRESOLVED"
        flags.append({**flag, "addressed": addressed, "status": status, "rejection_reason": rejection})
        if flag["severity"] == "CRITICAL" and flag.get("confirmed") is True:
            # 2026-12-10 user decision: AI review can never clear a confirmed critical flag; only fresh data does.
            if status == "RESOLVED":
                reasons.append(f"Confirmed critical flag {fid} ({flag.get('subject')}) requires fresh data; AI review cannot clear it")
            else:
                reasons.append(f"Critical flag {fid} unresolved: {flag.get('message', '')}".rstrip(": "))
        elif status != "RESOLVED":
            warnings.append(f"{fid}: {flag.get('message', '')}".rstrip(": "))
    verdict = "PASS"
    if state == "MISSING":
        verdict = "INSUFFICIENT_DATA"
        reasons.insert(0, "Consolidated quarterly income statement unavailable")
    elif state == "STALE":
        verdict = "HOLD"
        reasons.insert(0, f"Consolidated quarterly income statement ends {view.get('reporting_period_end')} "
                          f"({age} days old; limit {limit})")
    elif reasons:
        verdict = "HOLD"
    return {"verdict": verdict, "data_state": state, "threshold_days": limit, "reasons": reasons, "flags": flags, "warnings": warnings,
            "reporting_period_end": view.get("reporting_period_end"), "publication_at": _publication_at(view),
            "source_retrieved_at": view.get("source_retrieved_at")}


def forced_override(original, result: dict) -> dict | None:
    if result["verdict"] == "PASS":
        return None
    return {"forced_role": "Critical Review", "original_decision": getattr(original, "decision", None),
            "forced_decision": "HOLD", "reason": "; ".join(result["reasons"]) or result["verdict"]}


def _latest_filing_or_news_ts(conn: sqlite3.Connection, symbol: str, isin: str | None) -> int:
    """Latest verified filing/news timestamp touching symbol or isin (0 if tables absent or none)."""
    latest = 0
    sym = symbol.strip().upper()
    try:
        if isin:
            row = conn.execute(
                """SELECT MAX(COALESCE(s.last_seen, s.first_seen, 0))
                   FROM news_stories s
                   JOIN news_story_issuers i ON i.story_id = s.id
                   WHERE i.isin = ? OR UPPER(i.symbol) = ?""",
                (isin, sym),
            ).fetchone()
        else:
            row = conn.execute(
                """SELECT MAX(COALESCE(s.last_seen, s.first_seen, 0))
                   FROM news_stories s
                   JOIN news_story_issuers i ON i.story_id = s.id
                   WHERE UPPER(i.symbol) = ?""",
                (sym,),
            ).fetchone()
        if row and row[0]:
            latest = max(latest, int(row[0]))
    except sqlite3.OperationalError:
        pass
    try:
        if isin:
            row = conn.execute(
                """SELECT MAX(COALESCE(n.published_at, n.retrieved_at, 0))
                   FROM news_items n
                   JOIN news_item_issuers i ON i.item_id = n.id
                   WHERE i.isin = ? OR UPPER(i.symbol) = ?""",
                (isin, sym),
            ).fetchone()
        else:
            row = conn.execute(
                """SELECT MAX(COALESCE(n.published_at, n.retrieved_at, 0))
                   FROM news_items n
                   JOIN news_item_issuers i ON i.item_id = n.id
                   WHERE UPPER(i.symbol) = ?""",
                (sym,),
            ).fetchone()
        if row and row[0]:
            latest = max(latest, int(row[0]))
    except sqlite3.OperationalError:
        pass
    return latest


def preadmission_gate_check(
    store,
    symbol: str,
    isin: str | None,
    *,
    cache: dict | None = None,
    today=None,
    max_cache_size: int = 2000,
) -> str | None:
    """Read-only pre-admission check using the exact `evaluate_gate(...)` rules.

    Returns `"INVESTOR_GATE_INSUFFICIENT_DATA"` or `"INVESTOR_GATE_STALE"` only when
    local evidence already shows `INSUFFICIENT_DATA` or `STALE`. Never writes to
    `investor_gate_verdicts`, never blacklists permanently, never alters
    `require_investor_gate()`, and never skips unseen symbols or symbols with a
    filing/news event newer than the cached evidence.
    """
    from datetime import date as _date, datetime as _dt
    from hashlib import sha256
    from backend.investment import financial_series
    from backend.investor_analysis import earnings_view
    from backend.lifecycle import IST

    sym = symbol.strip().upper() if isinstance(symbol, str) else ""
    if not sym:
        return None
    today_date = today if isinstance(today, _date) else _dt.now(IST).date()
    today_iso = today_date.isoformat()
    stale_after_days = load_gate_settings(store).stale_after_days

    q_body = None
    q_hash = ""
    verdict_row = None
    latest_event_ts = 0
    with store.connect() as conn:
        verdict_row = conn.execute(
            """SELECT id, evaluated_at, verdict, data_state, reporting_period_end,
                      publication_at, source_retrieved_at
               FROM investor_gate_verdicts
               WHERE symbol=?
               ORDER BY evaluated_at DESC, id DESC LIMIT 1""",
            (sym,),
        ).fetchone()
        if isin:
            q_row = conn.execute(
                "SELECT body FROM research_cache WHERE key=?",
                (f"financial:{isin}:income-statement:quarterly",),
            ).fetchone()
            if not (q_row and q_row[0]):
                q_row = conn.execute(
                    "SELECT body FROM research_cache WHERE key=?",
                    (f"financial:{isin}:income-statement:quarterly:standalone",),
                ).fetchone()
            if q_row and q_row[0]:
                q_body = q_row[0]
                q_hash = sha256(str(q_body).encode("utf-8", errors="ignore")).hexdigest()[:16]
        latest_event_ts = _latest_filing_or_news_ts(conn, sym, isin)

    # Unseen symbols (no verdict and no cached quarterly financials) are never skipped.
    if verdict_row is None and q_body is None:
        return None

    verdict_id = int(verdict_row["id"]) if verdict_row else 0
    verdict_eval = int(verdict_row["evaluated_at"]) if verdict_row and verdict_row["evaluated_at"] else 0
    verdict_day = (
        _dt.fromtimestamp(verdict_eval, IST).date().isoformat()
        if verdict_eval > 0 else ""
    )
    fp = (sym, isin or "", today_iso, stale_after_days, verdict_id, verdict_day, q_hash, latest_event_ts)
    if cache is not None and sym in cache:
        cached_fp, cached_reason = cache[sym]
        if cached_fp == fp:
            return cached_reason

    reason: str | None = None
    # A new filing/news event after the last verdict lets the symbol through to re-fetch fresh data.
    if latest_event_ts > 0 and verdict_eval > 0 and latest_event_ts > verdict_eval:
        reason = None
    elif q_body is not None:
        try:
            parsed_q = json.loads(q_body) if isinstance(q_body, str) else q_body
        except (ValueError, TypeError):
            parsed_q = None
        if isinstance(parsed_q, dict) and str(parsed_q.get("units_in", "")).lower() == "crore":
            rows = financial_series({"income-statement": parsed_q}, "quarterly")
            ev = earnings_view(rows, today_date, stale_after_days)
            result = evaluate_gate({"earnings_view": ev, "red_flags": []}, None, set(), stale_after_days=stale_after_days)
            if result["verdict"] == "INSUFFICIENT_DATA":
                reason = "INVESTOR_GATE_INSUFFICIENT_DATA"
            elif result["data_state"] == "STALE":
                reason = "INVESTOR_GATE_STALE"
        else:
            # Corrupt/unusable cached quarterly payload fails through to live re-check if stale, else insufficient.
            ev = {"data_state": "MISSING"}
            result = evaluate_gate({"earnings_view": ev, "red_flags": []}, None, set(), stale_after_days=stale_after_days)
            if result["verdict"] == "INSUFFICIENT_DATA":
                reason = "INVESTOR_GATE_INSUFFICIENT_DATA"
    elif verdict_row is not None:
        # Only reuse a verdict with no quarterly cache for the same IST day; next day re-checks cleanly.
        if verdict_day == today_iso:
            rpe = verdict_row["reporting_period_end"]
            age_days = None
            if isinstance(rpe, str):
                try:
                    age_days = (today_date - _date.fromisoformat(rpe[:10])).days
                except ValueError:
                    age_days = None
            ev = {
                "data_state": verdict_row["data_state"],
                "reporting_period_end": rpe,
                "age_days": age_days,
                "publication_at": verdict_row["publication_at"],
                "source_retrieved_at": verdict_row["source_retrieved_at"],
            }
            result = evaluate_gate({"earnings_view": ev, "red_flags": []}, None, set(), stale_after_days=stale_after_days)
            if result["verdict"] == "INSUFFICIENT_DATA":
                reason = "INVESTOR_GATE_INSUFFICIENT_DATA"
            elif result["data_state"] == "STALE":
                reason = "INVESTOR_GATE_STALE"

    if cache is not None:
        if sym in cache:
            del cache[sym]
        elif len(cache) >= max_cache_size:
            oldest = next(iter(cache))
            del cache[oldest]
        cache[sym] = (fp, reason)
    return reason
