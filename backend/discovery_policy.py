"""Universe policy, durable market coverage and subscription priorities."""

from hashlib import sha256
from heapq import nsmallest
import json
import logging
import re
import threading
from time import time
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.lifecycle import UNIVERSE_SYMBOL, day_key
from backend.upstox import load_settings
from backend.upstox_routes import localhost_settings

log = logging.getLogger(__name__)
VALID_EXCHANGES = ("NSE", "BSE", "BOTH")

SCHEMA = """
CREATE TABLE IF NOT EXISTS discovery_catalog (
    instrument_key TEXT PRIMARY KEY, symbol TEXT NOT NULL, exchange TEXT NOT NULL, eligible INTEGER NOT NULL,
    active INTEGER NOT NULL, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS discovery_visits (
    day TEXT NOT NULL, instrument_key TEXT NOT NULL, symbol TEXT NOT NULL, ordinal INTEGER NOT NULL,
    observed INTEGER NOT NULL, quote TEXT, reason TEXT, PRIMARY KEY(day,instrument_key)
);
CREATE INDEX IF NOT EXISTS discovery_visits_day ON discovery_visits(day,ordinal);
CREATE TABLE IF NOT EXISTS discovery_checkpoints (
    day TEXT PRIMARY KEY, ordinal INTEGER NOT NULL, batch TEXT NOT NULL, completed_at INTEGER, next_at INTEGER,
    updated INTEGER NOT NULL, eligible INTEGER NOT NULL, policy TEXT NOT NULL, observed_seconds REAL NOT NULL DEFAULT 0
);
"""


class DiscoveryPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    exchange: Literal["BOTH", "NSE", "BSE"] = "BOTH"
    sector: str = Field("", max_length=100)
    watchlist_id: int | None = Field(None, ge=1)
    min_price: float = Field(0, ge=0, le=1_000_000, allow_inf_nan=False)
    max_price: float | None = Field(None, gt=0, le=1_000_000, allow_inf_nan=False)
    min_turnover: int = Field(500_000, ge=0, le=10**12)
    min_change_pct: float | None = Field(None, ge=-100, le=100, allow_inf_nan=False)
    horizon: Literal["trading", "long_term"] = "trading"

    @model_validator(mode="after")
    def range(self):
        if self.max_price is not None and self.max_price < self.min_price:
            raise ValueError("Maximum price must be at least the minimum price")
        return self


class Focus(BaseModel):
    symbol: str = Field(max_length=54, pattern="^" + UNIVERSE_SYMBOL.pattern.removesuffix(r"\Z") + "$")


def active_exchange(conn) -> str:
    """Return active exchange focus ('NSE' | 'BSE' | 'BOTH'), falling back to policy.exchange."""
    row = conn.execute("SELECT value FROM settings WHERE key='exchange_focus'").fetchone()
    if row and row[0] in VALID_EXCHANGES:
        return row[0]
    return policy_for(conn).exchange


def set_active_exchange(store, exchange: str, *, actor: str = "user", source: str = "api") -> str:
    """Normalize, validate, and atomically sync active exchange across all settings layers with audit."""
    normalized = str(exchange or "").strip().upper()
    if normalized not in VALID_EXCHANGES:
        raise ValueError(f"Unsupported exchange: {exchange!r}. Expected one of NSE, BSE, BOTH.")
    with store.connect() as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('exchange_focus',?)", (normalized,))
        policy_row = conn.execute("SELECT value FROM settings WHERE key='market_discovery_policy'").fetchone()
        policy = DiscoveryPolicy.model_validate_json(policy_row[0]) if policy_row else DiscoveryPolicy()
        if not policy_row or policy.exchange != normalized:
            conn.execute(
                "INSERT OR REPLACE INTO settings(key,value) VALUES ('market_discovery_policy',?)",
                (policy.model_copy(update={"exchange": normalized}).model_dump_json(),),
            )
        up_row = conn.execute("SELECT value FROM settings WHERE key='upstox_market'").fetchone()
        if up_row:
            try:
                up_cfg = json.loads(up_row[0])
            except ValueError:
                log.warning("upstox_market setting is not valid JSON; leaving it unchanged while syncing exchange=%s", normalized)
                up_cfg = None
            if isinstance(up_cfg, dict) and up_cfg.get("exchange") != normalized:
                up_cfg["exchange"] = normalized
                conn.execute(
                    "INSERT OR REPLACE INTO settings(key,value) VALUES ('upstox_market',?)",
                    (json.dumps(up_cfg),),
                )
        else:
            from backend.upstox import MarketSettings

            conn.execute(
                "INSERT OR REPLACE INTO settings(key,value) VALUES ('upstox_market',?)",
                (MarketSettings(exchange=normalized).model_dump_json(),),
            )
        store.audit("exchange_focus_updated", {"exchange": normalized, "source": source}, conn, actor=actor)
    return normalized


def policy_for(conn):
    record = conn.execute("SELECT value FROM settings WHERE key='market_discovery_policy'").fetchone()
    return DiscoveryPolicy.model_validate_json(record[0]) if record else DiscoveryPolicy()


def roster(conn, catalog, policy):
    sectors = dict(conn.execute("SELECT instrument_key,sector FROM instrument_sectors")) if policy.sector else {}
    allowed = {row[0] for row in conn.execute("SELECT instrument_key FROM watchlist_members WHERE watchlist_id=?", (policy.watchlist_id,))}
    return {symbol: item for symbol, item in catalog.items()
            if (policy.exchange == "BOTH" or item["instrument_key"].startswith(policy.exchange + "_EQ|"))
            and (not policy.sector or (item.get("sector") or sectors.get(item["instrument_key"]) or "").casefold() == policy.sector.casefold())
            and (policy.watchlist_id is None or item["instrument_key"] in allowed)}


_ISIN_RE = re.compile(r"IN[A-Z0-9]{10}")


def primary_listings(catalog, exchange="BOTH"):
    """Choose one eligible venue per ISIN while retaining all listings for discovery."""
    by_issuer = {}
    for symbol, item in catalog.items():
        key = item["instrument_key"]
        venue, _, isin = key.partition("|")
        if not item.get("autonomous_eligible", True) or exchange != "BOTH" and venue != exchange + "_EQ":
            continue
        issuer = isin if _ISIN_RE.fullmatch(isin) else key
        current = by_issuer.get(issuer)
        if not current or (venue != "NSE_EQ", key, symbol) < current:
            by_issuer[issuer] = (venue != "NSE_EQ", key, symbol)
    return {item[1] for item in by_issuer.values()}


UNAVAILABLE_REASONS = {"Quote unavailable": "API_QUOTE_MISSING", "Quote price or timestamp unavailable": "INVALID_PRICE_OR_LTT"}


def quote_state(fetched, traded, volume, now, reason=None, ttl=60):
    if fetched is None or traded is None or reason in UNAVAILABLE_REASONS:
        return "UNAVAILABLE"
    if not -5 <= now - fetched <= ttl:
        return "FEED_STALE"
    if volume == 0 or not -5 <= now - traded <= 60:
        return "ILLIQUID_NO_RECENT_TRADE"
    return "ACTIVE"


def next_batch(conn, catalog, day, limit):
    order = dict(conn.execute("SELECT instrument_key,ordinal FROM discovery_visits WHERE day=?", (day,)))
    unseen = [symbol for symbol, item in catalog.items() if item["instrument_key"] not in order]
    if unseen:
        # Stable day-specific order prioritizes unseen listings without favouring alphabetical order.
        return nsmallest(limit, unseen, key=lambda symbol: sha256(f"{day}:{catalog[symbol]['instrument_key']}".encode()).digest())
    return nsmallest(limit, catalog, key=lambda symbol: order[catalog[symbol]["instrument_key"]])


def filter_quote(policy, quote, reason):
    if reason or not quote:
        return reason
    if quote["price"] < policy.min_price or policy.max_price is not None and quote["price"] > policy.max_price:
        return "Price outside discovery range"
    if quote["turnover"] < policy.min_turnover:
        return "Turnover below discovery threshold"
    if policy.min_change_pct is not None and quote["change_pct"] < policy.min_change_pct:
        return "Momentum below discovery threshold"
    if policy.horizon == "long_term":
        return "Long-term policy · research only"
    return None


def synchronize(conn, catalog, day, *, exchanges=None):
    if exchanges:
        clean = tuple(ex for ex in exchanges if ex in ("NSE", "BSE"))
        if clean:
            marks = ",".join("?" for _ in clean)
            conn.execute(f"UPDATE discovery_catalog SET active=0 WHERE active=1 AND exchange IN ({marks})", clean)
    else:
        conn.execute("UPDATE discovery_catalog SET active=0 WHERE active=1")
    conn.executemany("""INSERT INTO discovery_catalog VALUES(?,?,?,?,1,?,?)
        ON CONFLICT(instrument_key) DO UPDATE SET symbol=excluded.symbol,exchange=excluded.exchange,
        eligible=excluded.eligible,active=1,last_seen=excluded.last_seen""",
        [(item["instrument_key"], symbol, item["instrument_key"].split("_", 1)[0],
          int(item.get("autonomous_eligible", True)), day, day) for symbol, item in catalog.items()])


_COV_LOCK = threading.Lock()
_CATALOG_CACHE: dict = {}  # key -> (totals_companies, selected, eligible, execution)
_VISITS_CACHE: dict = {}   # key -> list[(key, reason, traded, volume, fetched)]
_RESULT_CACHE: dict = {}   # key -> coverage dict
_RESULT_CACHE_MAX = 16


def _db_identity(conn) -> str:
    try:
        row = conn.execute("PRAGMA database_list").fetchone()
        return row[2] if row and row[2] else ""
    except Exception:
        return ""


def coverage(conn, market, now=None, *, exchange=None):
    now = int(time()) if now is None else int(now)
    today = day_key(now)
    db_id = _db_identity(conn)
    record = conn.execute("SELECT * FROM discovery_checkpoints WHERE day=?", (today,)).fetchone()
    policy = policy_for(conn)
    effective_exchange = exchange if exchange in VALID_EXCHANGES else policy.exchange
    effective_policy = policy if effective_exchange == policy.exchange else policy.model_copy(update={"exchange": effective_exchange})
    policy_json = effective_policy.model_dump_json()
    cur = conn.cursor()
    cur.row_factory = None
    cat_row = cur.execute(
        "SELECT COUNT(*), MAX(last_seen) FROM discovery_catalog WHERE active=1"
    ).fetchone()
    cat_count, cat_last_seen = (cat_row[0] or 0, cat_row[1] or "") if cat_row else (0, "")
    with market.lock:
        m_catalog_ref = market.catalog
        m_catalog_len = len(m_catalog_ref)
        m_days = tuple(sorted(getattr(market, "catalog_days", {}).items()))
        m_subscribed_set = market.subscribed
        priority = dict(getattr(market, "stream_reasons", {}))
        changes = list(getattr(market, "subscription_changes", []))
        venue_status = [market.segments.get(venue + "_EQ") for venue in ("NSE", "BSE")
                        if effective_policy.exchange in (venue, "BOTH")]
    cat_key = (db_id, id(market), id(m_catalog_ref), m_catalog_len, m_days, cat_count, cat_last_seen, policy_json) if db_id else None
    cached_cat = None
    if cat_key is not None:
        with _COV_LOCK:
            cached_cat = _CATALOG_CACHE.get(cat_key)
    if cached_cat is not None:
        companies, known_keys, selected, eligible, execution, catalog_by_exchange, eligible_by_exchange, scope_universe = cached_cat
    else:
        totals_companies = cur.execute(
            "SELECT COUNT(DISTINCT substr(instrument_key,instr(instrument_key,'|')+1)) FROM discovery_catalog WHERE active=1"
        ).fetchone()[0]
        known = {sym: {"symbol": sym, "instrument_key": key, "autonomous_eligible": elig}
                 for sym, key, elig in cur.execute("SELECT symbol,instrument_key,eligible FROM discovery_catalog WHERE active=1")}
        with market.lock:
            known.update(market.catalog)
        known_keys = frozenset(known)
        catalog_by_exchange = {}
        eligible_by_exchange = {}
        for item in known.values():
            key = item.get("instrument_key") or ""
            ex = key.split("_", 1)[0] if "_EQ|" in key else "UNKNOWN"
            catalog_by_exchange[ex] = catalog_by_exchange.get(ex, 0) + 1
            if item.get("autonomous_eligible", True):
                eligible_by_exchange[ex] = eligible_by_exchange.get(ex, 0) + 1
        catalog_by_exchange = dict(sorted(catalog_by_exchange.items()))
        eligible_by_exchange = dict(sorted(eligible_by_exchange.items()))
        scope_universe = (
            sum(catalog_by_exchange.values()) if effective_policy.exchange == "BOTH"
            else catalog_by_exchange.get(effective_policy.exchange, 0)
        )
        selected = roster(conn, known, effective_policy)
        execution = primary_listings(selected, effective_policy.exchange)
        eligible = {item["instrument_key"] for item in selected.values()}
        companies = totals_companies or None
        if cat_key is not None:
            with _COV_LOCK:
                if len(_CATALOG_CACHE) >= 8:
                    _CATALOG_CACHE.clear()
                _CATALOG_CACHE[cat_key] = (
                    companies, known_keys, selected, eligible, execution,
                    catalog_by_exchange, eligible_by_exchange, scope_universe,
                )
    subscribed = sum(1 for name in m_subscribed_set if name in known_keys)
    checkpoint = record or conn.execute("SELECT * FROM discovery_checkpoints WHERE updated>0 ORDER BY day DESC LIMIT 1").fetchone()
    snapshot_day = checkpoint["day"] if checkpoint else today
    cp_ordinal = checkpoint["ordinal"] if checkpoint else 0
    cp_updated = checkpoint["updated"] if checkpoint else 0
    v_meta = cur.execute(
        "SELECT COUNT(*), MAX(observed) FROM discovery_visits WHERE day=?", (snapshot_day,)
    ).fetchone()
    v_count, v_max_obs = (v_meta[0] or 0, v_meta[1] or 0) if v_meta else (0, 0)
    visits_key = (db_id, snapshot_day, cp_ordinal, cp_updated, v_count, v_max_obs) if db_id else None
    watchlists_count = conn.execute("SELECT COUNT(*) FROM watchlists").fetchone()[0]
    positions_count = conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0]
    session = conn.execute("SELECT state FROM trading_sessions WHERE state IN ('ACTIVE','PAUSED','WIND_DOWN','ENDING') ORDER BY started DESC LIMIT 1").fetchone()
    session_phase = session[0] if session else "SESSION_IDLE"
    result_key = (visits_key, cat_key, now, subscribed, tuple(venue_status), positions_count, watchlists_count, session_phase) if (visits_key and cat_key) else None
    if result_key is not None:
        with _COV_LOCK:
            hit = _RESULT_CACHE.get(result_key)
        if hit is not None:
            return {
                **hit,
                "batch": json.loads(record["batch"]) if record else [],
                "subscription_reasons": priority,
                "subscription_changes": changes,
            }
    visit_rows = None
    if visits_key is not None:
        with _COV_LOCK:
            visit_rows = _VISITS_CACHE.get(visits_key)
    if visit_rows is None:
        visit_rows = cur.execute(
            """SELECT instrument_key, reason, quote->>'trade_time', quote->>'volume',
                      CASE WHEN quote IS NOT NULL THEN COALESCE(quote->>'fetched_at',observed) END
               FROM discovery_visits WHERE day=?""", (snapshot_day,)
        ).fetchall()
        if visits_key is not None:
            with _COV_LOCK:
                if len(_VISITS_CACHE) >= 4:
                    _VISITS_CACHE.clear()
                _VISITS_CACHE[visits_key] = visit_rows
    counts = dict.fromkeys(("ACTIVE", "ILLIQUID_NO_RECENT_TRADE", "FEED_STALE", "UNAVAILABLE"), 0)
    candidates = 0
    unavailable_reasons = {}
    for key, reason, traded, volume, fetched in visit_rows:
        if key not in eligible:
            continue
        state = quote_state(fetched, traded, volume, now, reason)
        counts[state] += 1
        if state == "ACTIVE" and reason is None and key in execution:
            candidates += 1
        elif state == "UNAVAILABLE":
            rcode = UNAVAILABLE_REASONS.get(reason, "NO_VALID_SNAPSHOT")
            unavailable_reasons[rcode] = unavailable_reasons.get(rcode, 0) + 1
    visited = sum(counts.values())
    limit = len(eligible)
    remaining = max(0, limit - visited)
    pace = visited / record["observed_seconds"] if record and record["observed_seconds"] and visited else None
    completed = conn.execute("SELECT MAX(completed_at) FROM discovery_checkpoints").fetchone()[0]
    market_phase = "MARKET_OPEN" if "NORMAL_OPEN" in venue_status else "MARKET_CLOSED" if all(venue_status) else "MARKET_STATUS_UNKNOWN"
    fresh, illiquid, feed_stale, unavailable = counts.values()
    universe = max(cat_count or len(known_keys), limit)  # eligible is drawn from `known` (DB catalogue plus live market catalogue), so the universe can never be smaller
    out = {"day": today, "exchange": effective_exchange, "universe": universe, "scope_universe": scope_universe,
            "companies": companies, "catalog_by_exchange": catalog_by_exchange,
            "eligible_by_exchange": eligible_by_exchange,
            "eligible": limit, "subscribed": subscribed, "scanned": visited, "unscanned": remaining,
            "coverage_pct": round(100 * visited / limit, 2) if limit else None, "fresh": fresh, "stale": illiquid + feed_stale,
            "unavailable": unavailable, "candidates": candidates, "batch": json.loads(record["batch"]) if record else [],
            "total_catalogue_listings": universe, "eligible_tradable_universe": len(execution),
            "unique_listings_attempted": visited, "quotes_fetched_ok": fresh + illiquid,
            "quotes_fresh_active": fresh, "quotes_illiquid_no_recent_trade": illiquid, "quotes_feed_stale": feed_stale,
            "quotes_unavailable": unavailable, "unavailable_reasons": unavailable_reasons,
            "ws_subscribed_count": subscribed, "executable_candidates_count": candidates if market_phase == "MARKET_OPEN" else 0,
            "market_phase": market_phase, "session_phase": session_phase, "snapshot_at": checkpoint["updated"] if checkpoint else None,
            "snapshot_day": snapshot_day,
            "last_full_at": completed, "next_rotation": record["next_at"] if record else None,
            "estimated_seconds": round(remaining / pace) if pace else None,
            "watchlists": watchlists_count,
            "positions": positions_count, "subscription_reasons": priority,
            "subscription_changes": changes}
    if result_key is not None:
        with _COV_LOCK:
            if len(_RESULT_CACHE) >= _RESULT_CACHE_MAX:
                _RESULT_CACHE.clear()
            _RESULT_CACHE[result_key] = out
    return out


def discovery_router(current_store, market):
    router = APIRouter(prefix="/api/discovery")

    @router.get("")
    def status(request: Request, exchange: Literal["BOTH", "NSE", "BSE"] | None = None):
        localhost_settings(request)
        store = current_store()
        with store.connect() as conn:
            return {"policy": policy_for(conn), "coverage": coverage(conn, market, exchange=exchange),
                    "watchlists": [dict(row) for row in conn.execute("SELECT id,name FROM watchlists ORDER BY name")],
                    "quota": market.status(load_settings(store))["read_budget"]}

    @router.put("/policy")
    def save(body: DiscoveryPolicy, request: Request):
        localhost_settings(request)
        store = current_store()
        if body.watchlist_id:
            with store.connect() as conn:
                if not conn.execute("SELECT 1 FROM watchlists WHERE id=?", (body.watchlist_id,)).fetchone():
                    raise HTTPException(422, "Select an existing watchlist")
        set_active_exchange(store, body.exchange, actor="user", source="discovery_policy")
        with store.connect() as conn:
            conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('market_discovery_policy',?)", (body.model_dump_json(),))
            store.audit("discovery_policy_saved", body.model_dump(mode="json"), conn, actor="user")
        return body

    @router.post("/focus")
    def focus(body: Focus, request: Request):
        localhost_settings(request)
        market.symbol_key(load_settings(current_store()), body.symbol)
        market.focus_instrument(body.symbol)
        return {"focused": body.symbol}

    return router
