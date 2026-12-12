"""Real Trading lock. Orders are never transmitted: REAL_ORDERS_PERMITTED is a build-time constant that no
setting, env var, route or UI can change. Only paper trading is effective."""
import json

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict
from typing import Literal

REAL_ORDERS_PERMITTED = False
LOCK_REASON = "Real Trading is locked in this build (REAL_ORDERS_PERMITTED is False); orders can only be previewed."


class RealTradingLocked(Exception):
    pass


def requested_mode(conn) -> str:
    row = conn.execute("SELECT value FROM settings WHERE key='trading_mode'").fetchone()
    return "REAL" if row and row[0] == "REAL" else "PAPER"


def mode(conn) -> str:
    # the stored value is only a request; it is never effective while the build lock holds
    return "REAL" if REAL_ORDERS_PERMITTED and requested_mode(conn) == "REAL" else "PAPER"


def check(name, ok, detail):
    return {"name": name, "ok": bool(ok), "detail": detail}


def static_checks(conn) -> list[dict]:
    """Gates that do not depend on a specific order."""
    checks = [check("Build lock", REAL_ORDERS_PERMITTED, LOCK_REASON)]
    try:
        from backend import broker_config
        status = broker_config.status(conn)
        missing = ", ".join(status.get("missing") or [])
        checks.append(check("Broker configured", status.get("configured"),
                            "Broker credentials configured" if status.get("configured") else "Broker not configured: " + (missing or "unknown")))
    except Exception:
        checks.append(check("Broker configured", False, "module unavailable"))
    stop = conn.execute("SELECT value FROM settings WHERE key='emergency_stop'").fetchone()
    active = not stop or stop[0] == "true"  # missing row fails closed
    checks.append(check("Emergency Stop", not active, "Emergency Stop is active" if active else "Emergency Stop is clear"))
    try:
        from backend import real_ledger
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        need = set(real_ledger.TABLES)
        ok = need <= tables and callable(getattr(real_ledger, "summary", None))
        checks.append(check("Real-ledger isolation", ok, "Separate real_* tables exist; paper tables are never shared" if ok
                            else "Real ledger tables missing: " + ", ".join(sorted(need - tables))))
    except Exception:
        checks.append(check("Real-ledger isolation", False, "module unavailable"))
    return checks


PER_ORDER = ("Five-specialist approval", "Investor gate", "Independent risk validation", "Explicit per-order confirmation")


def readiness(conn) -> dict:
    pending = [check(name, False, "Evaluated per order; run an order preview") for name in PER_ORDER]
    # implemented but never ok while the build lock holds: they guard a path that cannot run
    built = [check("Real-ledger risk engine", False, "Implemented (real cash and real positions only, limits in real_risk_limits); "
                   "inactive while Real Trading is locked"),
             check("Per-order confirmation", False, "Implemented (one-time 60 s token bound to the order preview); "
                   "cannot be redeemed while Real Trading is locked")]
    return {"mode": requested_mode(conn), "effective_mode": "PAPER", "real_locked": True, "lock_reason": LOCK_REASON,
            "checks": static_checks(conn) + pending + built}


class ModeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["PAPER", "REAL"]


def trading_mode_router(current_store) -> APIRouter:
    router = APIRouter(prefix="/api/trading-mode")

    @router.get("")
    def get_mode(request: Request):
        from backend.upstox_routes import localhost_settings

        localhost_settings(request)
        with current_store().connect() as conn:
            return readiness(conn)

    @router.put("")
    def put_mode(body: ModeRequest, request: Request):
        from backend.upstox_routes import localhost_settings

        localhost_settings(request)
        store = current_store()
        with store.connect() as conn:
            if body.mode == "REAL":
                store.audit("trading_mode_request", {"requested": "REAL", "granted": False, "reason": LOCK_REASON}, conn)
                raise_locked = True
            else:
                conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('trading_mode','PAPER')")
                store.audit("trading_mode_request", {"requested": "PAPER", "granted": True}, conn)
                raise_locked = False
            result = readiness(conn)
        if raise_locked:  # raised after the with-block so the audit row commits
            raise HTTPException(423, result["lock_reason"])
        return result

    return router
