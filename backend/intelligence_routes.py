from datetime import datetime
from time import time

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from typing import Literal

from backend.intelligence import (CATEGORIES, ISIN, SOURCES, SUSPECT, SYMBOL, Evidence, detail, dismiss_hold,
                                  events, ingest, preferences, public_url, save_preferences, set_hold)
from backend.upstox_routes import localhost_settings


class PublicReference(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbol: str = Field("", max_length=54)
    category: str
    title: str = Field(min_length=1, max_length=200)
    url: str = Field(max_length=800)
    published_at: datetime | None = None
    stance: Literal["positive", "negative", "neutral"] = "neutral"
    public_authorized: bool


class SuspectFlag(BaseModel):
    model_config = ConfigDict(extra="forbid")
    identifier: str = Field(min_length=1, max_length=54)
    reason: Literal["Unverified leak", "Suspected confidential disclosure", "Unpublished price-sensitive information"]


def intelligence_router(worker, current_store):
    router = APIRouter(prefix="/api/intelligence", dependencies=[])

    @router.get("/settings")
    def settings(request: Request):
        localhost_settings(request)
        return {"values": preferences(current_store()), "providers": SOURCES, "categories": CATEGORIES,
                "policy": "Public, permitted collection only. Manual references and quarantined material cannot inform automated decisions."}

    @router.put("/settings")
    def save(settings: dict, request: Request):
        localhost_settings(request)
        from backend.intelligence import IntelligenceSettings
        try:
            value = IntelligenceSettings.model_validate(settings)
            save_preferences(current_store(), value)
        except ValueError:
            raise HTTPException(422, "Invalid corporate intelligence settings. Check ranges, symbols, and SEC contact email.") from None
        return {"values": value}

    @router.get("/events")
    def list_events(request: Request, category: str | None = None, symbol: str | None = Query(None, max_length=54),
                    sort: Literal["recent", "score"] = "recent", upcoming: bool = False):
        localhost_settings(request)
        if category and category not in CATEGORIES:
            raise HTTPException(422, "Unknown intelligence category")
        return events(current_store(), category=category, symbol=symbol, sort=sort, upcoming=upcoming)

    @router.get("/events/{event_id}")
    def read_event(event_id: int, request: Request):
        localhost_settings(request)
        item = detail(current_store(), event_id)
        if not item:
            raise HTTPException(404, "Event not found")
        return item

    @router.get("/status")
    def status(request: Request):
        localhost_settings(request)
        store = current_store()
        config = preferences(store)
        with store.connect() as conn:
            sources = [dict(row) for row in conn.execute("SELECT * FROM intel_source_status ORDER BY source")]
            holds = [dict(row) for row in conn.execute("SELECT * FROM intel_holds WHERE cleared_at IS NULL ORDER BY created_at DESC")]
            alerts = conn.execute("SELECT COUNT(*) FROM intel_events WHERE materiality>=? AND published_at BETWEEN ? AND ?",
                                  (config.materiality, int(time()) - config.freshness_hours * 3600, int(time()))).fetchone()[0]
            symbols = conn.execute("SELECT COUNT(DISTINCT symbol) FROM intel_events WHERE symbol <> ''").fetchone()[0]
        return {"enabled": config.enabled, "refreshing": worker.run_lock.locked(),
                "next_refresh": worker.next_refresh, "last_error": worker.error, "sources": sources,
                "alerts": alerts, "covered_symbols": symbols, "holds": holds, "settings": config}

    @router.post("/refresh")
    async def refresh(request: Request):
        localhost_settings(request)
        if worker.run_lock.locked():
            raise HTTPException(409, "A refresh is already in progress")
        if not preferences(current_store()).enabled:
            raise HTTPException(409, "Enable collection in Corporate Intelligence settings first")
        # Keep the request bounded. The next background pass still follows the configured schedule.
        await worker.refresh(current_store())
        await worker.refresh_market(current_store(), preferences(current_store()))
        return {"refreshed": True}

    @router.post("/references")
    def public_reference(reference: PublicReference, request: Request):
        localhost_settings(request)
        symbol = reference.symbol.strip().upper()
        if symbol and not SYMBOL.fullmatch(symbol):
            raise HTTPException(422, "Enter an exchange symbol or leave it blank for an unlinked public event")
        if not reference.public_authorized or SUSPECT.search(reference.title):
            if symbol:
                set_hold(current_store(), symbol, "Possible confidential or unverified information")
            return {"status": "QUARANTINED" if symbol else "DISCARDED"}
        link = public_url(reference.url)
        if not link or not reference.title.strip() or reference.category not in CATEGORIES:
            raise HTTPException(422, "Enter a public HTTPS source URL and a supported category")
        if reference.published_at and reference.published_at.tzinfo is None:
            raise HTTPException(422, "Publication timestamp must include a timezone")
        event_id = ingest(current_store(), Evidence(
            symbol, reference.category, reference.title.strip(), "manual", "operator-reference", link, link,
            original_url=link, published_at=int(reference.published_at.timestamp()) if reference.published_at else None,
            reliability="Operator-submitted public reference", verified=False, stance=reference.stance, materiality=40,
            limitation="Operator-attested only. Nexus did not fetch or verify the link. Excluded from automated evidence.",
        ))
        return {"status": "RECORDED" if event_id else "UNCHANGED", "id": event_id}

    @router.post("/holds")
    def flag(record: SuspectFlag, request: Request):
        localhost_settings(request)
        identifier = record.identifier.strip().upper()
        if not SYMBOL.fullmatch(identifier):
            raise HTTPException(422, "Enter an exchange symbol or issuer ISIN")
        set_hold(current_store(), identifier, record.reason, identifier if ISIN.fullmatch(identifier) else None)
        return {"status": "QUARANTINED"}

    @router.post("/holds/{issuer}/dismiss")
    def dismiss(issuer: str, request: Request):
        localhost_settings(request)
        if not dismiss_hold(current_store(), issuer):
            raise HTTPException(404, "Active compliance hold not found")
        return {"status": "DISCARDED"}

    return router
