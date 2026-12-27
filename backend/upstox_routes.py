"""Local API for Upstox market-data settings and allowlisted research queries."""

from datetime import date
import json
import logging
import re
from time import time
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from typing import Literal

from backend.upstox import INDEX_KEYS, MarketError, MarketSettings, jwt_expiry_claims, load_settings, market_day, store_settings

log = logging.getLogger(__name__)

KEY = re.compile(r"[A-Z0-9_]{2,20}\|[a-zA-Z0-9 ._&-]{1,60}\Z")
FUNDAMENTALS = {"profile", "balance-sheet", "cash-flow", "income-statement",
                "share-holdings", "key-ratios", "corporate-actions", "competitors"}


def validate_key(value):
    if not KEY.fullmatch(value):
        raise HTTPException(422, "Enter a valid Upstox instrument key")
    return value


def localhost_settings(request):
    host = request.headers.get("host", "")
    origin = request.headers.get("origin")
    if (request.url.hostname not in {"localhost", "127.0.0.1", "::1"}
            or (origin and origin != f"{request.url.scheme}://{host}")
            or request.headers.get("sec-fetch-site") == "cross-site"):
        raise HTTPException(403, "Open settings on the local Nexus address")


LABEL = "Read-only market data. Orders are locked."


def algo_data_router(current_store):
    """Algo Execution app: read-only data route. The token is write-only; saving never touches the trading lock."""
    from backend import upstox_algo_data as algo

    router = APIRouter(prefix="/api/upstox-algo-data")
    headers = {"Cache-Control": "no-store"}

    def current():
        with current_store().connect() as conn:
            on = algo.enabled(conn)
        saved = algo.algo_vault().path.is_file()
        return JSONResponse({"enabled": on, "token_set": saved, "active": on and saved, "label": LABEL}, headers=headers)

    @router.get("")
    def get(request: Request):
        localhost_settings(request)
        return current()

    @router.put("")
    async def put(request: Request):
        localhost_settings(request)
        if request.headers.get("content-type", "").partition(";")[0] != "application/json":
            raise HTTPException(415, "JSON is required")
        vault = algo.algo_vault()
        try:
            buffer = bytearray()
            async for chunk in request.stream():
                buffer.extend(chunk)
                if len(buffer) > 16000:
                    raise ValueError
            body = json.loads(buffer)
            if not isinstance(body, dict) or set(body) - {"token", "enabled"}:
                raise ValueError
            secret, flag = body.get("token", ""), body.get("enabled")
            if not isinstance(secret, str) or flag is not None and not isinstance(flag, bool):
                raise ValueError
            secret = secret.strip()
            if secret and (not 20 <= len(secret) <= 4096 or not secret.isascii() or any(ord(c) <= 32 for c in secret)):
                raise ValueError
        except (ValueError, TypeError):
            raise HTTPException(422, "Invalid Algo data token or flag") from None  # fixed text: never echo input
        if flag and not secret and not vault.path.is_file():
            raise HTTPException(422, "Save the Algo data token before enabling the route")
        try:
            if secret:
                await run_in_threadpool(vault.save, secret)
        except OSError:
            raise HTTPException(503, "Windows could not save the token securely") from None
        store = current_store()
        if flag is not None:
            store.set_setting(algo.FLAG, "true" if flag else "false")
        store.audit("algo_data_config_saved", {"enabled": flag, "token_replaced": bool(secret)})
        return current()

    @router.delete("/token")
    def delete_token(request: Request):
        localhost_settings(request)
        algo.algo_vault().path.unlink(missing_ok=True)
        current_store().audit("algo_data_token_cleared", {})
        return current()

    return router


def upstox_router(market, current_store, *, on_reconnected=None):
    router = APIRouter(prefix="/api/upstox")

    def notify_reconnected():
        if on_reconnected is None:
            return
        try:
            on_reconnected()
        except Exception as exc:  # noqa: BLE001 - reconnect notification is advisory
            log.warning("on_reconnected callback failed: %s", exc)

    def settings():
        return load_settings(current_store())

    def current_status(value):
        result = market.status(value)
        with current_store().connect() as conn:
            stamp = conn.execute("SELECT value FROM settings WHERE key='upstox_last_connection_test'").fetchone()
        result["last_test"] = stamp[0] if stamp else None
        return result

    @router.get("/status")
    def status(request: Request):
        localhost_settings(request)
        return JSONResponse(current_status(settings()), headers={"Cache-Control": "no-store"})

    @router.put("/settings", include_in_schema=False)
    async def save(request: Request):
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
            secret = body.pop("token", "").strip()
            value = MarketSettings.model_validate({**body, "enabled": True})
            if secret and (not 20 <= len(secret) <= 4096 or not secret.isascii() or any(ord(c) <= 32 for c in secret)):
                raise ValueError
            if value.created and (value.created > market_day() or (value.expires and value.created > value.expires)):
                raise ValueError
            if value.expires and value.expires < market_day():
                raise ValueError
        except (ValueError, TypeError, AttributeError, ValidationError):
            raise HTTPException(422, "Invalid market credential or validity dates") from None
        old = await run_in_threadpool(settings)
        if not secret and (old.auth_type != value.auth_type or not market.secrets.path.is_file()):
            raise HTTPException(422, "Enter a credential for the selected authentication type")
        if secret:
            claims = jwt_expiry_claims(secret)
            if claims.get("exp") and claims["exp"] <= time():
                raise HTTPException(422, "The pasted Upstox token has already expired. Generate a fresh token and try again.")
        try:
            if secret:
                await run_in_threadpool(market.secrets.save, secret)
            store = current_store()
            await run_in_threadpool(store_settings, store, value, credential_replaced=bool(secret))
            from backend.discovery_policy import set_active_exchange

            await run_in_threadpool(set_active_exchange, store, value.exchange, actor="user", source="upstox_settings")
            audit_detail = {
                "auth_type": value.auth_type,
                "exchange": value.exchange,
                "enabled": value.enabled,
                "static_ip_registered": value.static_ip_registered,
                "universe_limit": value.universe_limit,
                "full_depth_limit": value.full_depth_limit,
                "scan_batch_size": value.scan_batch_size,
                "scan_parallel_batches": value.scan_parallel_batches,
                "tier_one_size": value.tier_one_size,
                "scan_interval_seconds": value.scan_interval_seconds,
                "rotate_subscriptions": value.rotate_subscriptions,
                "created": value.created.isoformat() if value.created else None,
                "expires": value.expires.isoformat() if value.expires else None,
                "credential_replaced": bool(secret),
            }
            await run_in_threadpool(store.audit, "upstox_settings_updated", audit_detail, actor="user")
        except OSError:
            raise HTTPException(503, "Windows could not save the credential securely") from None
        await market.change_connection(value)
        notify_reconnected()
        return JSONResponse(current_status(value), headers={"Cache-Control": "no-store"})

    @router.post("/test")
    def test(request: Request):
        localhost_settings(request)
        result = market.test_connection(settings())
        current_store().set_setting("upstox_last_connection_test", result["checked_at"])
        return result

    @router.post("/connection/{action}")
    async def connection(action: Literal["reconnect", "disconnect"], request: Request):
        localhost_settings(request)
        value = (await run_in_threadpool(settings)).model_copy(update={"enabled": action == "reconnect"})
        if value.enabled:
            await run_in_threadpool(market.token, value)
        await run_in_threadpool(store_settings, current_store(), value)
        await market.change_connection(value)
        if value.enabled:
            notify_reconnected()
        return current_status(value)

    @router.get("/instruments")
    def instruments(exchange: Literal["NSE", "BSE"] = "NSE", q: str = Query("", max_length=60), page: int = Query(1, ge=1)):
        search = q.casefold()
        matches = [row for row in market.master(exchange) if not search or search in
                   " ".join(str(row.get(key, "")) for key in ("trading_symbol", "name", "instrument_key")).casefold()]
        return {"total": len(matches), "page": page, "rows": matches[(page - 1) * 50:page * 50]}

    @router.get("/data/{dataset}")
    def data(dataset: str, request: Request, key: str = INDEX_KEYS["NIFTY 50"], symbol: str | None = None,
             expiry: date | None = None, day: date | None = None, exchange: Literal["NSE", "BSE"] = "NSE",
             page: int = Query(1, ge=1, le=100), quantity: int = Query(1, ge=1, le=10000),
             price: float = Query(1, gt=0, le=1000000), side: Literal["BUY", "SELL"] = "BUY",
             product: Literal["D", "I"] = "D"):
        localhost_settings(request)
        config = settings()
        if symbol:
            key = market.symbol_key(config, symbol)
        validate_key(key)
        params = None
        if dataset in {"quotes", "ltp"}:
            path = "/v3/market-quote/" + dataset
            params = {"instrument_key": key}
        elif dataset in FUNDAMENTALS:
            isin = key.partition("|")[2]
            if not re.fullmatch(r"IN[A-Z0-9]{10}", isin):
                raise HTTPException(422, "This endpoint requires an equity ISIN")
            path = f"/v2/fundamentals/{quote(isin, safe='')}/{dataset}"
            if dataset in {"balance-sheet", "cash-flow", "income-statement"}:
                params = {"type": "consolidated", "fs": "true"}
                if dataset == "income-statement":
                    params["time_period"] = "yearly"
        elif dataset == "news":
            path = "/v2/news"
            params = {"category": "instrument_keys", "instrument_keys": key, "page_number": page}
        elif dataset in {"chain", "contract"}:
            path = "/v2/option/" + dataset
            params = {"instrument_key": key}
            if dataset == "chain" and expiry is None:
                raise HTTPException(422, "Option chain requires an expiry date")
            if expiry:
                params["expiry_date"] = expiry.isoformat()
        elif dataset in {"fii", "dii"}:
            path = "/v2/market/" + dataset
            params = {"data_type": "NSE_EQ|CASH", "interval": "1D"}
        elif dataset in {"status", "timings", "holidays"}:
            suffix = {"status": "/" + exchange, "timings": "/" + str(day or market_day()), "holidays": ""}
            path = "/v2/market/" + dataset + suffix[dataset]
        elif dataset == "brokerage":
            path = "/v2/charges/brokerage"
            params = {"instrument_token": key, "quantity": quantity, "price": price,
                      "product": product, "transaction_type": side}
        elif dataset == "funds-margin":
            if not config.static_ip_registered:
                raise HTTPException(403, "Account access requires a registered static IP")
            path = "/v3/user/get-funds-and-margin"
        else:
            raise HTTPException(404, "Unknown read-only dataset")
        result = market.get(config, path, params)
        return JSONResponse({"source": "UPSTOX", "data": result}, headers={"Cache-Control": "no-store"})

    return router
