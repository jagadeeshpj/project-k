"""Saved venue-specific research watchlists."""

import sqlite3
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from backend.lifecycle import UNIVERSE_SYMBOL
from backend.upstox import MarketError, load_settings
from backend.upstox_routes import localhost_settings


SCHEMA = """
CREATE TABLE IF NOT EXISTS watchlists (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE UNIQUE, description TEXT NOT NULL,
    list_type TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS watchlist_members (
    id INTEGER PRIMARY KEY, watchlist_id INTEGER NOT NULL REFERENCES watchlists(id) ON DELETE CASCADE,
    instrument_key TEXT NOT NULL, trading_symbol TEXT NOT NULL, exchange TEXT NOT NULL,
    added_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, added_reason TEXT, thesis TEXT,
    UNIQUE(watchlist_id,instrument_key)
);
"""


class Watchlist(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=500)
    list_type: Literal["manual", "strategy", "ai_shortlist", "ipo", "multibagger"] = "manual"


class Member(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    symbol: str = Field(min_length=1, max_length=54)
    added_reason: str = Field(default="", max_length=240)
    thesis: str = Field(default="", max_length=2000)


def ensure_list(conn, identifier):
    row = conn.execute("SELECT * FROM watchlists WHERE id=?", (identifier,)).fetchone()
    if not row:
        raise HTTPException(404, "Watchlist unavailable")
    return dict(row)


UNAVAILABLE = "Instrument list unavailable; try again later"


def catalog_identity(market, store, symbol):
    symbol = symbol.upper()
    if not UNIVERSE_SYMBOL.fullmatch(symbol):
        raise HTTPException(422, "Use an NSE trading symbol or BSE:SYMBOL")
    try:
        key = market.symbol_key(load_settings(store), symbol)
    except MarketError as error:
        if error.status < 500:
            raise HTTPException(error.status, str(error)) from None
        raise HTTPException(502, UNAVAILABLE) from None
    except Exception:  # master fetch/parse failures must not surface as a bare 500
        raise HTTPException(502, UNAVAILABLE) from None
    venue = "BSE" if symbol.startswith("BSE:") else "NSE"
    if not key.startswith(venue + "_EQ|"):
        raise HTTPException(422, "Choose a cash-equity instrument")
    return key, symbol.removeprefix("BSE:"), venue


def watchlist_router(current_store, market):
    router = APIRouter(prefix="/api/watchlists")

    @router.get("")
    def lists(request: Request):
        localhost_settings(request)
        with current_store().connect() as conn:
            return [dict(row) for row in conn.execute("""SELECT w.*,(SELECT COUNT(*) FROM watchlist_members WHERE watchlist_id=w.id) AS members
                    FROM watchlists w ORDER BY w.name""")]

    @router.post("", status_code=201)
    def create(body: Watchlist, request: Request):
        localhost_settings(request)
        try:
            with current_store().connect() as conn:
                cursor = conn.execute("INSERT INTO watchlists(name,description,list_type) VALUES(?,?,?)", (body.name, body.description, body.list_type))
                return ensure_list(conn, cursor.lastrowid)
        except sqlite3.IntegrityError:
            raise HTTPException(409, "A watchlist with this name already exists") from None

    @router.get("/{identifier}")
    def get(identifier: int, request: Request):
        localhost_settings(request)
        with current_store().connect() as conn:
            watched = ensure_list(conn, identifier)
            members = [dict(row) for row in conn.execute("SELECT * FROM watchlist_members WHERE watchlist_id=? ORDER BY exchange,trading_symbol", (identifier,))]
        quotes, _ = market.quote_snapshot()
        for row in members:
            symbol = row["trading_symbol"] if row["exchange"] == "NSE" else "BSE:" + row["trading_symbol"]
            quote = quotes.get(symbol)
            row.update(symbol=symbol, price=quote.get("price") if quote else None, change_pct=quote.get("change_pct") if quote else None,
                       observed_at=quote.get("trade_time") if quote else None, quote_source=quote.get("source") if quote else "UNAVAILABLE")
        return {**watched, "members": members}

    @router.put("/{identifier}")
    def change(identifier: int, body: Watchlist, request: Request):
        localhost_settings(request)
        try:
            with current_store().connect() as conn:
                conn.execute("UPDATE watchlists SET name=?,description=?,list_type=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                             (body.name, body.description, body.list_type, identifier))
                return ensure_list(conn, identifier)
        except sqlite3.IntegrityError:
            raise HTTPException(409, "A watchlist with this name already exists") from None

    @router.delete("/{identifier}")
    def remove(identifier: int, request: Request, confirm: bool = False):
        localhost_settings(request)
        with current_store().connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            ensure_list(conn, identifier)
            if not confirm and conn.execute("SELECT 1 FROM watchlist_members WHERE watchlist_id=? LIMIT 1", (identifier,)).fetchone():
                raise HTTPException(409, "Confirm deletion of this watchlist and its members")
            conn.execute("DELETE FROM watchlists WHERE id=?", (identifier,))
        return {"removed": True}

    @router.post("/{identifier}/members", status_code=201)
    def add(identifier: int, body: Member, request: Request):
        localhost_settings(request)
        store = current_store()
        key, symbol, exchange = catalog_identity(market, store, body.symbol)
        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            ensure_list(conn, identifier)
            conn.execute("""INSERT INTO watchlist_members(watchlist_id,instrument_key,trading_symbol,exchange,added_reason,thesis)
                VALUES(?,?,?,?,?,?) ON CONFLICT(watchlist_id,instrument_key) DO UPDATE SET added_reason=excluded.added_reason,thesis=excluded.thesis""",
                         (identifier, key, symbol, exchange, body.added_reason, body.thesis))
            conn.execute("UPDATE watchlists SET updated_at=CURRENT_TIMESTAMP WHERE id=?", (identifier,))
        return {"instrument_key": key}

    @router.delete("/{identifier}/members/{key}")
    def remove_member(identifier: int, key: str, request: Request):
        localhost_settings(request)
        with current_store().connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            ensure_list(conn, identifier)
            if not conn.execute("DELETE FROM watchlist_members WHERE watchlist_id=? AND instrument_key=?", (identifier, key)).rowcount:
                raise HTTPException(404, "Instrument is not in this watchlist")
            conn.execute("UPDATE watchlists SET updated_at=CURRENT_TIMESTAMP WHERE id=?", (identifier,))
        return {"removed": True}

    @router.post("/{identifier}/research/{run_id}")
    def add_research(identifier: int, run_id: str, request: Request):
        localhost_settings(request)
        with current_store().connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            ensure_list(conn, identifier)
            run = conn.execute("SELECT state FROM research_runs WHERE id=?", (run_id,)).fetchone()
            if not run:
                raise HTTPException(404, "Research run unavailable")
            if run[0] not in {"COMPLETED", "PARTIAL"}:
                raise HTTPException(409, "Select completed research with saved provisional results")
            saved = conn.execute("""INSERT OR IGNORE INTO watchlist_members(watchlist_id,instrument_key,trading_symbol,exchange,added_reason)
                SELECT ?,s.instrument_key,CASE WHEN s.symbol LIKE 'BSE:%' THEN substr(s.symbol,5) ELSE s.symbol END,
                       CASE WHEN s.symbol LIKE 'BSE:%' THEN 'BSE' ELSE 'NSE' END,'Provisional research shortlist'
                FROM historical_screen s JOIN historical_findings f USING(run_id,symbol) WHERE s.run_id=? AND s.state='RANKED'
                AND f.state IN ('COMPLETE','TARGETED','PARTIAL','DETERMINISTIC') ORDER BY s.score DESC LIMIT 50""", (identifier, run_id))
            if saved.rowcount:
                conn.execute("UPDATE watchlists SET updated_at=CURRENT_TIMESTAMP WHERE id=?", (identifier,))
        return {"added": saved.rowcount}

    return router
