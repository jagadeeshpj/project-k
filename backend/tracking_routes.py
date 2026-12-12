from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from backend import tracking
from backend.upstox_routes import localhost_settings


class TrackBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbol: str = Field(max_length=60)
    reason: str = Field(max_length=500)


def tracking_router(current_store):
    router = APIRouter(prefix="/api/tracking")

    @router.get("")
    def listing(request: Request):
        localhost_settings(request)
        with current_store().connect() as conn:
            return {"items": tracking.list_tracked(conn)}

    @router.post("", status_code=201)
    def add(body: TrackBody, request: Request):
        localhost_settings(request)
        try:
            with current_store().connect() as conn:
                return tracking.track(conn, body.symbol, body.reason)
        except ValueError as exc:
            raise HTTPException(422, str(exc))

    @router.delete("/{symbol}")
    def remove(symbol: str, request: Request):
        localhost_settings(request)
        with current_store().connect() as conn:
            if not tracking.untrack(conn, symbol):
                raise HTTPException(404, "Symbol is not tracked")
        return {"removed": symbol.strip().upper()}

    return router
