"""Upstox order-permission (broker) configuration. Saving it never enables real trading:
the lock lives in backend/trading_mode.py. The order token is a separate DPAPI secret
from the read-only market-data token, and no response ever echoes it."""

import json
import os
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from backend.upstox_routes import localhost_settings
from backend.upstox_secret import WindowsTokenStore

KEY = "broker_config"
NO_STORE = {"Cache-Control": "no-store"}


class BrokerSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    client_id: str = Field("", max_length=40, pattern=r"^[A-Za-z0-9_-]*$")
    product: Literal["CNC", "MIS"] = "CNC"
    exchange: Literal["NSE", "BSE"] = "NSE"
    order_tag_prefix: str = Field("NEXUS", max_length=16, pattern=r"^[A-Za-z0-9_-]*$")
    static_ip_note: str = Field("", max_length=300)


def vault() -> WindowsTokenStore:
    # Separate file from the market-data token (upstox-market.dpapi).
    return WindowsTokenStore(Path(os.environ.get("LOCALAPPDATA", "")) / "NexusPro" / "upstox-order.dpapi")


def load(conn) -> BrokerSettings:
    row = conn.execute("SELECT value FROM settings WHERE key=?", (KEY,)).fetchone()
    try:
        return BrokerSettings.model_validate(json.loads(row[0])) if row else BrokerSettings()
    except (ValueError, TypeError):
        return BrokerSettings()  # corrupt row: report unconfigured rather than crash


def status(conn) -> dict:
    s = load(conn)
    token = vault().path.is_file()
    missing = [name for name, ok in (("client_id", bool(s.client_id)), ("order_token", token)) if not ok]
    return {"configured": not missing, "client_id": s.client_id, "client_id_set": bool(s.client_id), "order_token_set": token,
            "product": s.product, "exchange": s.exchange, "order_tag_prefix": s.order_tag_prefix,
            "static_ip_note": s.static_ip_note, "missing": missing}


def broker_config_router(current_store) -> APIRouter:
    router = APIRouter(prefix="/api/broker-config")

    def current():
        with current_store().connect() as conn:
            return status(conn)

    @router.get("")
    def get(request: Request):
        localhost_settings(request)
        return JSONResponse(current(), headers=NO_STORE)

    @router.put("")
    async def put(request: Request):
        localhost_settings(request)
        if request.headers.get("content-type", "").partition(";")[0] != "application/json":
            raise HTTPException(415, "JSON is required")
        try:
            buffer = bytearray()
            async for chunk in request.stream():
                buffer.extend(chunk)
                if len(buffer) > 16000:
                    raise ValueError
            body = json.loads(buffer)
            if not isinstance(body, dict):
                raise ValueError
            token = body.pop("order_token", "")
            if not isinstance(token, str):
                raise ValueError
            token = token.strip()
            value = BrokerSettings.model_validate(body)
            if token and (not 20 <= len(token) <= 4096 or not token.isascii() or any(ord(c) <= 32 for c in token)):
                raise ValueError
        except (ValueError, TypeError, ValidationError):
            # Fixed message: pydantic's own errors would echo the submitted input.
            raise HTTPException(422, "Invalid broker settings or order token format") from None
        try:
            if token:
                await run_in_threadpool(vault().save, token)
        except OSError:
            raise HTTPException(503, "Windows could not save the order token securely") from None
        store = current_store()
        store.set_setting(KEY, value.model_dump_json())
        store.audit("broker_config_saved", {**value.model_dump(), "order_token_replaced": bool(token)})
        return JSONResponse(current(), headers=NO_STORE)

    @router.delete("/token")
    def delete_token(request: Request):
        localhost_settings(request)
        vault().path.unlink(missing_ok=True)
        current_store().audit("broker_order_token_cleared", {})
        return JSONResponse(current(), headers=NO_STORE)

    return router
