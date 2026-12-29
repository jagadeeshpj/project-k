"""Idempotent triggers, evidence fingerprint, reuse and freshness rules (DS 9, U2).

Pure detectors plus a tiny persistence layer. Triggers never create orders; reuse is for research and display only
and never replaces the mandatory execution-time gates.
"""
import hashlib
import json
from dataclasses import asdict, dataclass
from typing import Callable, Literal

KINDS = ("price_move", "abnormal_volume", "corporate_announcement", "material_news", "fundamentals_change", "risk_flag",
         "level_reached", "portfolio_deterioration", "better_opportunity")
_FILING_CATEGORIES = {"announcement", "upcoming", "contracts", "rating", "filing"}
_OFFICIAL_CLASSES = {"official", "exchange_filing", "company_disclosure"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS shortlist_triggers(
  key TEXT PRIMARY KEY, kind TEXT, symbol TEXT, isin TEXT, horizon TEXT, detected_at INT, source_ref TEXT,
  materiality INT, detail TEXT,
  state TEXT DEFAULT 'NEW' CHECK(state IN ('NEW','DETERMINISTIC_DONE','AI_QUEUED','REUSED','SUPPRESSED','DONE')),
  handled_at INT, outcome TEXT);
CREATE INDEX IF NOT EXISTS idx_shortlist_triggers_state ON shortlist_triggers(state, detected_at);
"""


@dataclass(frozen=True)
class Trigger:
    key: str
    kind: str
    symbol: str
    isin: str | None
    horizon: str | None
    source_ref: str
    materiality: int
    detail: dict


def init(conn) -> None:
    conn.executescript(SCHEMA)


def _pct(a: float, b: float) -> float:
    return abs(a - b) / b * 100


def price_trigger(symbol, horizon, *, ref_close, ref_date, price, atr_pct, settings) -> Trigger | None:
    if not ref_close or price is None:
        return None
    move = _pct(price, ref_close)
    thr = settings.intraday_move_pct if horizon == "intraday" else settings.price_move_pct
    if move < thr and not (atr_pct and move >= settings.atr_multiple * atr_pct):
        return None
    if move < thr:  # ATR-only hit: bucket against the ATR threshold
        thr = settings.atr_multiple * atr_pct
    bucket = int(move // thr)
    return Trigger(f"price:{symbol}:{ref_date}:{bucket}", "price_move", symbol, None, horizon, ref_date, 60,
                   {"move_pct": round(move, 2), "ref_close": ref_close, "price": price})


def volume_trigger(symbol, *, day, rel_volume, settings) -> Trigger | None:
    if rel_volume is None or rel_volume < settings.rel_volume:
        return None
    return Trigger(f"volume:{symbol}:{day}:{int(rel_volume)}", "abnormal_volume", symbol, None, None, day, 55,
                   {"rel_volume": rel_volume})


def event_triggers(rows: list[dict], *, source: Literal["intel", "news"], floor: Callable[[str], int]) -> list[Trigger]:
    out = []
    for r in rows:
        cat = r.get("category") or ""
        fl = floor(cat)
        score = r.get("score")
        if score is not None and score < fl:
            continue
        mat = int(score if score is not None else fl)
        official = r.get("item_class") in _OFFICIAL_CLASSES or cat in _FILING_CATEGORIES
        key, kind = (f"filing:{source}:{r['id']}", "corporate_announcement") if official else (f"news:{source}:{r['id']}", "material_news")
        out.append(Trigger(key, kind, r["symbol"], r.get("isin"), None, f"{source}:{r['id']}", mat, {"category": cat}))
    return out


def fundamentals_trigger(*, symbol, isin, previous_hash, rows, settings) -> Trigger | None:
    h = hashlib.sha256(json.dumps(rows, sort_keys=True, default=str).encode()).hexdigest()[:16]
    # ponytail: any hash change counts (new period or restated value); the >10% ratio filter needs prior values, add when rows carry them
    if previous_hash is None or previous_hash == h:
        return None
    return Trigger(f"fund:{isin or symbol}:{h}", "fundamentals_change", symbol, isin, None, h, 60, {"hash": h})


def risk_trigger(*, symbol, isin, previous: set, current: set) -> Trigger | None:
    new = sorted(set(current) - set(previous))
    if not new:
        return None
    h = hashlib.sha256("|".join(sorted(current)).encode()).hexdigest()[:16]
    return Trigger(f"risk:{isin or symbol}:{h}", "risk_flag", symbol, isin, None, h, 80, {"new": new})


def level_triggers(*, positions, plans, quotes, settings) -> list[Trigger]:
    out, prox = [], settings.level_proximity_pct
    for p in positions:
        ltp = (quotes.get(p["symbol"]) or {}).get("ltp")
        if not ltp:
            continue
        for lvl in ("stop", "target"):
            v = p.get(f"{lvl}_price")
            if v and _pct(ltp, v) <= prox:
                out.append(Trigger(f"level:{p['symbol']}:pos{p['id']}:{lvl}", "level_reached", p["symbol"], p.get("isin"),
                                   None, f"pos{p['id']}", 90, {"level": lvl, "ltp": ltp}))
    for pl in plans:
        ltp = (quotes.get(pl["symbol"]) or {}).get("ltp")
        if ltp and pl["entry_low"] * (1 - prox / 100) <= ltp <= pl["entry_high"] * (1 + prox / 100):
            out.append(Trigger(f"level:{pl['symbol']}:plan{pl['id']}:entry", "level_reached", pl["symbol"], pl.get("isin"),
                               None, f"plan{pl['id']}", 70, {"level": "entry", "ltp": ltp}))
    return out


def deterioration_triggers(*, positions, quotes, gate_rows, research_labels, settings) -> list[Trigger]:
    out = []
    for p in positions:
        sym, ltp = p["symbol"], (quotes.get(p["symbol"]) or {}).get("ltp")
        reasons = []
        dist = p["entry_price"] - p["stop_price"] if p.get("stop_price") else 0
        if ltp and dist > 0 and (p["entry_price"] - ltp) >= settings.deterioration_stop_fraction * dist:
            reasons.append("loss")
        if sym in gate_rows and gate_rows[sym].get("verdict") != "PASS":
            reasons.append("gate")
        if research_labels.get(sym) == "STALE":
            reasons.append("stale")
        for r in reasons:
            out.append(Trigger(f"deteriorate:{p['id']}:{r}", "portfolio_deterioration", sym, p.get("isin"), None,
                               f"pos{p['id']}", 85, {"reason": r}))
    return out


def better_opportunity(*, held, candidates, day, settings) -> list[Trigger]:
    out, held_syms = [], {h.symbol for h in held}
    for h in held:
        if h.score is None:
            continue
        pool = [c for c in candidates if c.horizon == h.horizon and c.symbol not in held_syms and c.score is not None]
        best = max(pool, key=lambda c: c.score, default=None)
        if best and best.score - h.score >= settings.better_margin:
            out.append(Trigger(f"better:{h.symbol}:{best.symbol}:{day}", "better_opportunity", best.symbol, best.isin,
                               h.horizon, h.symbol, 50, {"held": h.symbol, "margin": round(best.score - h.score, 2)}))
    return out


def record(conn, triggers: list[Trigger], *, now: int) -> list[str]:
    new = []
    for t in triggers:
        cur = conn.execute(
            "INSERT OR IGNORE INTO shortlist_triggers(key,kind,symbol,isin,horizon,detected_at,source_ref,materiality,detail)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (t.key, t.kind, t.symbol, t.isin, t.horizon, now, t.source_ref, t.materiality, json.dumps(t.detail)))
        if cur.rowcount:
            new.append(t.key)
    conn.commit()
    return new


def pending(conn, *, limit: int = 100) -> list[dict]:
    cur = conn.execute("SELECT * FROM shortlist_triggers WHERE state='NEW' ORDER BY materiality DESC, detected_at LIMIT ?",
                       (limit,))
    cols = [c[0] for c in cur.description]
    rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    for r in rows:
        r["detail"] = json.loads(r["detail"] or "{}")
    return rows


def mark(conn, key: str, state: str, outcome: dict) -> None:
    conn.execute("UPDATE shortlist_triggers SET state=?, outcome=?, handled_at=strftime('%s','now') WHERE key=?",
                 (state, json.dumps(outcome), key))
    conn.commit()


def since(conn, symbol: str, after: int) -> int:
    return conn.execute("SELECT COUNT(*) FROM shortlist_triggers WHERE symbol=? AND detected_at>? AND state!='SUPPRESSED'",
                        (symbol, after)).fetchone()[0]


@dataclass(frozen=True)
class EvidenceParts:
    symbol: str
    horizon: str
    ref_date: str
    close_bucket: int
    max_story_id: int | None
    max_intel_id: int | None
    fundamentals_hash: str | None
    gate_verdict_id: int | None = None
    risk_hash: str | None = None
    policy_digest: str = ""
    gate_status: str | None = None


def fingerprint(parts: EvidenceParts) -> str:
    data = asdict(parts)
    # Exclude autoincrement verdict id so a Stage-4 PASS->PASS re-record does not invalidate its own research.
    # gate_status remains in the hash so PASS->HOLD / INSUFFICIENT_DATA changes still invalidate immediately.
    data.pop("gate_verdict_id", None)
    body = json.dumps(data, sort_keys=True, default=str)
    return "shortlist-evidence:v1:" + hashlib.sha256(body.encode()).hexdigest()


def reusable(prior, *, fingerprint, now, price, triggers_since, horizon, settings) -> tuple[bool, str]:
    """U2: reuse only when fresh and nothing changed. Missing data means no reuse. Never bypasses execution gates."""
    if not prior:
        return False, "no prior"
    if prior.get("status") != "COMPLETE":
        return False, "not complete"
    if prior.get("fingerprint") != fingerprint:
        return False, "evidence changed"
    if prior.get("completed_at") is None:
        return False, "completion time unavailable"
    if now - prior["completed_at"] > settings.ttl_seconds[horizon]:
        return False, "expired"
    if triggers_since > 0:
        return False, "material trigger"
    ref = prior.get("ref_close")
    if price is None or not ref:
        return False, "price unavailable"
    if _pct(price, ref) > settings.drift_pct[horizon]:
        return False, "price drift"
    return True, "reused"


def freshness_label(*, age_s, ttl_s, drift_pct, drift_limit, trigger_pending, blocked, available,
                    fingerprint_match: bool | None = None) -> str:
    """fingerprint_match False (research ran on other evidence) is STALE. None means not checked: display only;
    shortlist_brain.consolidate enforces the match independently before any ALERT/ENGINE_ELIGIBLE."""
    if blocked:
        return "BLOCKED"
    if not available or age_s is None:
        return "UNAVAILABLE"
    if fingerprint_match is False or trigger_pending or age_s > ttl_s or (drift_pct is not None and drift_pct > drift_limit):
        return "STALE"
    return "FRESH" if age_s <= 0.5 * ttl_s else "AGING"
