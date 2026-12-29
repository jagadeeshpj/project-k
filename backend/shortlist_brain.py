"""Stage 5: deterministic Main Brain. Reads gates independently; only ever hints the engine, never executes."""
import json
from dataclasses import dataclass, field

from backend import investor_gate, lifecycle, news_risk, strategy_book
from backend.intelligence import held

SCHEMA = """
CREATE TABLE IF NOT EXISTS shortlist_outcomes(
  symbol TEXT, horizon TEXT, fingerprint TEXT, decided_at INT, status TEXT, reasons TEXT, evidence TEXT,
  PRIMARY KEY(symbol,horizon,fingerprint));
"""


@dataclass
class GateReads:
    verdicts: list[dict] = field(default_factory=list)
    news_block: dict | None = None
    news_checked: bool = False  # I8: unwired news risk is UNKNOWN, never clear
    intel_hold: bool = False
    session: dict | None = None
    entry_cutoff: float | None = None
    emergency_stop: bool = False
    paper_mode: bool = False
    authorized: frozenset = frozenset()  # horizons whose strategy the user authorized; research never authorizes


@dataclass
class Outcome:
    symbol: str
    horizon: str
    status: str
    reasons: list[str]
    evidence: dict


def news_block(conn):
    """The wired news-risk read: open CONFIRMED_CRITICAL / SERIOUS / ORDINARY holds for the issuer (ISIN, every venue)."""
    return lambda symbol, isin: news_risk.blocking(conn, symbol, isin)


def read_gates(conn, store, symbol: str, isin: str | None, *, now: int, news_block) -> GateReads:
    """news_block is required: a callable (symbol, isin) -> block dict or None, or None when news risk is not wired."""
    syms = {symbol.upper()}
    if isin:
        syms.update(r[0] for r in conn.execute("SELECT DISTINCT symbol FROM investor_gate_verdicts WHERE issuer=?", (isin,)))
    verdicts = [dict(v) for s in sorted(syms) if (v := investor_gate.latest_verdict(conn, s))]
    session = lifecycle.active(conn)
    cutoff = paper = None
    if session:
        cutoff = lifecycle.entry_cutoff(session)
        paper = lifecycle.settings_of(session).mode == "paper"
    return GateReads(verdicts=verdicts, news_block=news_block(symbol, isin) if news_block else None,
                     news_checked=news_block is not None,
                     intel_hold=held(conn, symbol, isin), session=dict(session) if session else None,
                     entry_cutoff=cutoff, emergency_stop=store.setting("emergency_stop") == "true", paper_mode=bool(paper),
                     authorized=frozenset(h for h, s in strategy_book.load(conn).strategies.items() if s.authorized))


def _blocks(g: GateReads, now: int) -> list[str]:
    out = []
    if g.emergency_stop:
        out.append("Emergency Stop")
    if g.intel_hold:
        out.append("intelligence hold")
    if g.news_block:
        out.append("news risk block")
    for v in g.verdicts:
        if v["verdict"] != "PASS":
            out.append(f"investor gate {v['symbol']} is {v['verdict']}")
        elif v["expires_at"] <= now:
            out.append(f"investor gate PASS for {v['symbol']} expired")
    return out


def _session_ok(g: GateReads, now: int) -> bool:
    return bool(g.session and g.session.get("state") == "ACTIVE" and g.paper_mode
                and g.entry_cutoff is not None and now < g.entry_cutoff)


def consolidate(dossier, research: dict | None, gates: GateReads, *, freshness: str, now: int) -> Outcome:
    ev = {"fingerprint": dossier.fingerprint, "gate_verdict_ids": [v.get("id") for v in gates.verdicts if v.get("id") is not None],
          "finding_id": (research or {}).get("finding_id"), "freshness": freshness}

    def out(status, reasons):
        return Outcome(dossier.symbol, dossier.horizon, status, reasons, ev)

    blocks = _blocks(gates, now) + (["freshness blocked"] if freshness == "BLOCKED" else [])
    if blocks:
        return out("BLOCKED", blocks)
    if not dossier.passes:
        return out(dossier.status, list(dossier.blockers))
    if not gates.verdicts:
        return out("INCOMPLETE", ["no investor gate verdict on record"])
    if research is None:
        return out("MONITOR", ["no research finding"])
    if research.get("fingerprint") != dossier.fingerprint:  # C2: approvals from an older evidence set never count
        return out("MONITOR", ["evidence changed"])
    if freshness in ("STALE", "UNAVAILABLE"):
        return out("MONITOR", ["research stale" if freshness == "STALE" else "research freshness unavailable"])
    if research.get("status") != "COMPLETE" or research.get("approvals") != 5 or research.get("objections"):
        return out("MONITOR", [f"research not unanimous: {research.get('approvals', 0)}/5 approve, "
                               f"status {research.get('status')}, objections {research.get('objections') or 0}"])
    if not gates.news_checked:
        return out("MONITOR", ["news risk unchecked"])
    # User decision 1: every horizon may hint the engine, each gated by its own strategy authorization.
    if dossier.horizon in gates.authorized and _session_ok(gates, now):
        return out("ENGINE_ELIGIBLE", ["hint only: engine re-runs all gates"])
    return out("ALERT", ["all research and gate conditions met"])


def record_outcome(conn, outcome: Outcome, fingerprint: str, *, now: int) -> bool:
    """Upsert, one row per (symbol, horizon, fingerprint): the latest decision on the same evidence wins, so a later
    STALE or BLOCKED replaces an earlier ENGINE_ELIGIBLE. True when the row is new or its status changed."""
    prior = conn.execute("SELECT status FROM shortlist_outcomes WHERE symbol=? AND horizon=? AND fingerprint=?",
                         (outcome.symbol, outcome.horizon, fingerprint)).fetchone()
    conn.execute("""INSERT INTO shortlist_outcomes VALUES (?,?,?,?,?,?,?) ON CONFLICT(symbol,horizon,fingerprint) DO UPDATE
                    SET decided_at=excluded.decided_at, status=excluded.status, reasons=excluded.reasons, evidence=excluded.evidence""",
                 (outcome.symbol, outcome.horizon, fingerprint, now, outcome.status,
                  json.dumps(outcome.reasons), json.dumps(outcome.evidence, default=str)))
    return prior is None or prior[0] != outcome.status


def engine_hints(conn, *, now: int, max_age_s: int = 1800) -> dict[str, str]:
    """{symbol: horizon}, newest first: the latest outcome per (symbol, horizon) must be a fresh ENGINE_ELIGIBLE.
    A symbol eligible on several horizons takes its newest. The engine re-checks the strategy authorization."""
    rows = conn.execute(
        """SELECT symbol,horizon FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY symbol,horizon ORDER BY decided_at DESC, rowid DESC) rn
           FROM shortlist_outcomes) WHERE rn=1 AND status='ENGINE_ELIGIBLE' AND decided_at>=?
           ORDER BY decided_at DESC""", (now - max_age_s,)).fetchall()
    out = {}
    for symbol, horizon in rows:
        out.setdefault(symbol, horizon)
    return out
