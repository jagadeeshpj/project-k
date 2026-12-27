"""Read-only Decision Centre endpoints: decision list with reasons, full gate verdict (incl. flags) and holds/blocks."""

import json
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request, Response

from backend.activity import label, redacted
from backend.intelligence import canonical_symbol, held
from backend.upstox_routes import localhost_settings

SYNTHETIC_NEWS_BASELINE = "neutral synthetic news baseline"
LEGACY_AGENT_NAMES = frozenset({"Quant", "Research"})


def is_legacy_synthetic_decision(row) -> bool:
    """Return True if a decisions row contains synthetic news baseline text or legacy pre-rename agent names."""
    try:
        raw_reports = row["reports"]
    except (KeyError, IndexError, TypeError):
        return False
    if not isinstance(raw_reports, str) or not raw_reports:
        return False
    if SYNTHETIC_NEWS_BASELINE in raw_reports.lower():
        return True
    try:
        parsed = json.loads(raw_reports)
    except (ValueError, TypeError):
        return False
    if not isinstance(parsed, list):
        return False
    return any(isinstance(r, dict) and r.get("agent") in LEGACY_AGENT_NAMES for r in parsed)


def _verdict(row):
    if not row:
        return None
    out = {k: row[k] for k in ("id", "symbol", "issuer", "verdict", "data_state", "threshold_days", "reporting_period_end",
                              "publication_at", "source_retrieved_at", "candidate_id", "evaluated_at", "expires_at")}
    for key in ("reasons", "flags", "warnings"):
        out[key] = json.loads(row[key])
    out["forced"] = row["forced"] is not None
    return out


def decision_router(current_store):
    router = APIRouter(prefix="/api/decision-centre")

    @router.get("/list")
    def decisions(
        request: Request,
        response: Response,
        limit: int = Query(200, ge=1, le=500),
        exchange: Literal["BOTH", "NSE", "BSE"] = "BOTH",
        include_legacy: bool = False,
    ):
        localhost_settings(request)
        with current_store().connect() as conn:
            if include_legacy:
                rows = conn.execute("""SELECT d.*,o.reason,o.rating,o.state AS state FROM decisions d
                    LEFT JOIN research_decisions r ON r.decision_id=d.id LEFT JOIN opportunity_records o ON o.id=r.candidate
                    ORDER BY d.id DESC LIMIT ?""", (limit,)).fetchall()
            else:
                rows = conn.execute("""SELECT d.*,o.reason,o.rating,o.state AS state FROM decisions d
                    LEFT JOIN research_decisions r ON r.decision_id=d.id LEFT JOIN opportunity_records o ON o.id=r.candidate
                    ORDER BY d.id DESC""").fetchall()
        out = []
        legacy_excluded_count = 0
        for row in rows:
            item = dict(row)
            sym = str(item.get("symbol") or "").upper()
            if exchange == "BSE" and not sym.startswith("BSE:"):
                continue
            if exchange == "NSE" and sym.startswith("BSE:"):
                continue
            if not include_legacy and is_legacy_synthetic_decision(row):
                legacy_excluded_count += 1
                continue
            if len(out) >= limit:
                continue
            reports = []
            for r in json.loads(row["reports"]):
                if not isinstance(r, dict):
                    continue
                entry = {"agent": label(r.get("agent")), "verdict": label(r.get("verdict")), "rationale": redacted(r.get("rationale")),
                         "gate": r.get("gate")}
                for field in ("source", "model"):
                    if r.get(field) is not None:
                        entry[field] = label(r.get(field))
                for field in ("objections", "objections_checked", "unresolved_risks"):
                    if isinstance(r.get(field), list):
                        entry[field] = [redacted(v) if isinstance(v, str) else v for v in r[field]]
                reports.append(entry)
            item["reports"] = reports
            out.append(item)
        response.headers["X-Legacy-Excluded-Count"] = str(legacy_excluded_count)
        return out

    @router.get("/gate/{symbol}")
    def gate(symbol: str, request: Request):
        localhost_settings(request)
        symbol = symbol.strip().upper()
        if not symbol or len(symbol) > 54:
            raise HTTPException(422, "Enter an exchange symbol")
        key = canonical_symbol(symbol)
        with current_store().connect() as conn:
            rows = conn.execute("SELECT * FROM investor_gate_verdicts WHERE symbol=? ORDER BY evaluated_at DESC, id DESC LIMIT 10",
                                (symbol,)).fetchall()
            issuers = {key, *(r["issuer"] for r in rows if r["issuer"])}
            holds = [dict(h) for h in conn.execute(
                f"SELECT issuer,reason,created_at FROM intel_holds WHERE cleared_at IS NULL AND issuer IN ({','.join('?' * len(issuers))})",
                tuple(issuers))]
        if holds:  # same rule as /api/investor-analysis: a held issuer's verdict details are withheld
            return {"symbol": symbol, "blocked": True, "latest": None, "history": [], "holds": holds}
        return {"symbol": symbol, "blocked": False, "latest": _verdict(rows[0] if rows else None),
                "history": [_verdict(r) for r in rows[1:]], "holds": []}

    @router.get("/holds")
    def holds(request: Request):
        localhost_settings(request)
        with current_store().connect() as conn:
            active = [dict(h) for h in conn.execute("SELECT issuer,reason,created_at FROM intel_holds WHERE cleared_at IS NULL ORDER BY created_at DESC")]
            latest = conn.execute("""SELECT * FROM investor_gate_verdicts v WHERE id=(SELECT id FROM investor_gate_verdicts
                WHERE symbol=v.symbol ORDER BY evaluated_at DESC, id DESC LIMIT 1) AND verdict<>'PASS' ORDER BY evaluated_at DESC LIMIT 200""").fetchall()
            blocks = [_verdict(r) for r in latest if not held(conn, r["symbol"], r["issuer"])]
        return {"holds": active, "gate_blocks": blocks}

    return router
