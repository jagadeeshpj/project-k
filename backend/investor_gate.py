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
         result.get("publication_at"), result.get("source_retrieved_at"), json.dumps(result["reasons"]),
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
            "reporting_period_end": view.get("reporting_period_end"), "publication_at": view.get("publication_at"),
            "source_retrieved_at": view.get("source_retrieved_at")}


def forced_override(original, result: dict) -> dict | None:
    if result["verdict"] == "PASS":
        return None
    return {"forced_role": "Critical Review", "original_decision": getattr(original, "decision", None),
            "forced_decision": "HOLD", "reason": "; ".join(result["reasons"]) or result["verdict"]}
