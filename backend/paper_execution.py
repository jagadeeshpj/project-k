"""Deterministic simulated paper order execution engine.

Extends core.commit_paper_fill() and cash_equity_costs.paper_charges() with:
- MARKET, LIMIT, STOP_LOSS, and TARGET paper orders
- Order-book depth slippage and partial fills
- Pending, partially filled, filled, rejected, cancelled, and expired lifecycle states
- Cash/share reservations for pending orders
- Explicit auth-expiry, market-closed, market-holiday, stale-quote, circuit-limit, and liquidity checks

ABSOLUTE RULE: Strictly local paper simulation. Never transmits orders to Upstox or any broker.
"""

from __future__ import annotations

from datetime import datetime
import json
from math import isfinite
import sqlite3
from time import time
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from backend.cash_equity_costs import adverse_price, paper_charges
from backend.core import (
    INSTRUMENTS,
    PAPER_BUY_CAP,
    EmergencyStopConfirmRequired,
    RiskEngine,
    commit_paper_fill,
    paper_order_terms,
)
from backend.lifecycle import active as open_session, day_key, paise, reconcile, round_div
from backend.upstox import DEFAULT_TICK_SIZE, STALE_SECONDS, normalize_tick_size, validate_price_tick
from backend.upstox_routes import localhost_settings

OrderType = Literal["MARKET", "LIMIT", "STOP_LOSS", "TARGET"]
OrderSide = Literal["BUY", "SELL"]
OrderState = Literal["PENDING", "PARTIALLY_FILLED", "FILLED", "REJECTED", "CANCELLED", "EXPIRED"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS paper_pending_orders (
    id TEXT PRIMARY KEY,
    symbol TEXT NOT NULL,
    instrument_key TEXT,
    exchange TEXT,
    side TEXT NOT NULL CHECK(side IN ('BUY','SELL')),
    order_type TEXT NOT NULL CHECK(order_type IN ('MARKET','LIMIT','STOP_LOSS','TARGET')),
    quantity INTEGER NOT NULL CHECK(quantity > 0),
    filled_quantity INTEGER NOT NULL DEFAULT 0 CHECK(filled_quantity >= 0),
    remaining_quantity INTEGER NOT NULL CHECK(remaining_quantity >= 0),
    limit_price_paise INTEGER,
    trigger_price_paise INTEGER,
    slippage_bps INTEGER NOT NULL DEFAULT 5,
    state TEXT NOT NULL CHECK(state IN ('PENDING','PARTIALLY_FILLED','FILLED','REJECTED','CANCELLED','EXPIRED')),
    reserved_paise INTEGER NOT NULL DEFAULT 0,
    expires_at INTEGER,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    reason TEXT,
    fills_json TEXT NOT NULL DEFAULT '[]',
    plan_id TEXT,
    stop_paise INTEGER,
    target_paise INTEGER,
    session_id TEXT,
    issuer TEXT,
    require_manual_auth INTEGER NOT NULL DEFAULT 0,
    require_trade_plan INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS paper_pending_orders_state ON paper_pending_orders(state, symbol);
"""

OPEN_STATES = ("PENDING", "PARTIALLY_FILLED")


def init(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(paper_pending_orders)").fetchall()}
    if "require_manual_auth" not in cols:
        conn.execute("ALTER TABLE paper_pending_orders ADD COLUMN require_manual_auth INTEGER NOT NULL DEFAULT 0")
    if "require_trade_plan" not in cols:
        conn.execute("ALTER TABLE paper_pending_orders ADD COLUMN require_trade_plan INTEGER NOT NULL DEFAULT 0")


def pending_reserved_paise(conn: sqlite3.Connection, except_id: str | None = None) -> int:
    try:
        return int(conn.execute(
            "SELECT COALESCE(SUM(reserved_paise),0) FROM paper_pending_orders "
            "WHERE side='BUY' AND state IN ('PENDING','PARTIALLY_FILLED') AND id IS NOT ?",
            (except_id,),
        ).fetchone()[0] or 0)
    except sqlite3.OperationalError:
        return 0


def pending_sell_reserved_qty(conn: sqlite3.Connection, symbol: str, except_id: str | None = None) -> int:
    try:
        return int(conn.execute(
            "SELECT COALESCE(SUM(remaining_quantity),0) FROM paper_pending_orders "
            "WHERE side='SELL' AND symbol=? AND state IN ('PENDING','PARTIALLY_FILLED') AND id IS NOT ?",
            (symbol, except_id),
        ).fetchone()[0] or 0)
    except sqlite3.OperationalError:
        return 0


class PaperOrderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbol: str = Field(min_length=1, max_length=80)
    side: OrderSide
    order_type: OrderType = "MARKET"
    quantity: int = Field(gt=0, le=10_000)
    limit_price: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    trigger_price: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    slippage_bps: int = Field(default=5, ge=0, le=50)
    stop_price: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    target_price: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    ttl_seconds: int = Field(default=21600, ge=1, le=86400 * 7)
    request_id: str | None = Field(default=None, max_length=100)
    plan_id: str | None = Field(default=None, max_length=100)
    emergency_exit_confirmed: bool = False


def _attach_protection_if_configured(conn: sqlite3.Connection, symbol: str, side: str,
                                     stop_paise: int | None, target_paise: int | None) -> None:
    if side == "BUY" and stop_paise and target_paise:
        if not conn.execute("SELECT 1 FROM managed_positions WHERE symbol=?", (symbol,)).fetchone():
            conn.execute("INSERT INTO managed_positions(symbol,stop,target) VALUES(?,?,?)",
                         (symbol, stop_paise / 100, target_paise / 100))


def _row_to_dict(row: sqlite3.Row | dict) -> dict:
    d = dict(row)
    raw_fills = d.pop("fills_json", "[]")
    try:
        d["fills"] = json.loads(raw_fills) if isinstance(raw_fills, str) else list(raw_fills or [])
    except (TypeError, ValueError):
        d["fills"] = []
    total_qty = sum(int(f.get("quantity") or 0) for f in d["fills"])
    total_val = sum(
        int(f.get("quantity") or 0) * (int(f["price_paise"]) if f.get("price_paise") is not None else paise(f["price"]))
        for f in d["fills"]
    )
    d["average_fill_price_paise"] = round_div(total_val, total_qty) if total_qty > 0 else None
    d["average_fill_price"] = d["average_fill_price_paise"] / 100 if d["average_fill_price_paise"] is not None else None
    d["category"] = "PAPER_ORDER"
    d["real_broker_order"] = False
    return d


def list_paper_orders(conn: sqlite3.Connection, *, states: tuple[str, ...] | None = None, limit: int = 50) -> list[dict]:
    try:
        if states:
            marks = ",".join("?" * len(states))
            rows = conn.execute(
                f"SELECT * FROM paper_pending_orders WHERE state IN ({marks}) ORDER BY updated_at DESC, rowid DESC LIMIT ?",
                (*states, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM paper_pending_orders ORDER BY updated_at DESC, rowid DESC LIMIT ?",
                (limit,),
            ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [_row_to_dict(r) for r in rows]


def _market_quote(market, symbol: str, *, fixture: bool, now: float):
    """Return (tick_dict_or_None, segment_status_or_None, auth_error_or_None, holiday_bool)."""
    if fixture:
        if symbol not in INSTRUMENTS:
            return None, None, None, False
        base = INSTRUMENTS[symbol]
        return {
            "symbol": symbol,
            "price": float(base["price"]),
            "source": "SIMULATED",
            "trade_time": now,
            "received_at": now,
            "segment": "NSE_EQ",
            "volume": 100_000,
        }, "NORMAL_OPEN", None, False

    if market is None:
        return None, None, "Market feed is disconnected", False
    conn_state = getattr(market, "connection", "DISCONNECTED")
    cred_meta = getattr(market, "credential_metadata", None)
    auth_expired = False
    if isinstance(cred_meta, tuple) and len(cred_meta) == 2 and isinstance(cred_meta[1], dict):
        exp = cred_meta[1].get("exp")
        auth_expired = bool(exp and exp <= now)
    elif isinstance(cred_meta, dict):
        exp = cred_meta.get("exp")
        auth_expired = cred_meta.get("token_status") == "EXPIRED" or bool(exp and exp <= now)
    if conn_state == "AUTH_FAILED" or auth_expired:
        return None, None, "Upstox authentication expired. Reconnect at #upstox to enable live paper orders.", False
    if conn_state != "CONNECTED":
        return None, None, f"Market feed is {conn_state.lower()}", False

    quotes, _ = market.quote_snapshot([symbol])
    tick = quotes.get(symbol)
    if not tick:
        with market.lock:
            raw = market.quotes.get(symbol)
            segments = dict(market.segments)
        tick = raw
    else:
        with market.lock:
            segments = dict(market.segments)

    seg = (tick or {}).get("segment") or ("BSE_EQ" if symbol.startswith("BSE:") else "NSE_EQ")
    seg_status = segments.get(seg)
    venue = seg.partition("_")[0]
    holiday = False
    if hasattr(market, "trading_dates"):
        from backend.lifecycle import IST
        today = datetime.fromtimestamp(now, IST).date()
        td = market.trading_dates(seg + "|CHECK", today, today)
        if td == []:
            holiday = True
    return tick, seg_status, None, holiday


def _walk_depth(depth, side: str, remaining_qty: int, limit_paise: int | None, slippage_bps: int):
    """Walk order-book depth levels (bid_p, bid_q, ask_p, ask_q). Returns (vwap_fill_paise, avail_qty, slippage_paise)."""
    if not depth:
        return None, None, 0
    total_qty = 0
    total_val = 0
    for level in depth:
        if not isinstance(level, (tuple, list)) or len(level) < 4:
            continue
        bid_p, bid_q, ask_p, ask_q = level[:4]
        lvl_p = ask_p if side == "BUY" else bid_p
        lvl_q = ask_q if side == "BUY" else bid_q
        if not lvl_p or not lvl_q or not isfinite(lvl_p) or lvl_p <= 0 or lvl_q <= 0:
            continue
        lvl_paise = paise(lvl_p)
        if limit_paise is not None:
            if side == "BUY" and lvl_paise > limit_paise:
                continue
            if side == "SELL" and lvl_paise < limit_paise:
                continue
        take = min(int(lvl_q), remaining_qty - total_qty)
        if take <= 0:
            break
        total_qty += take
        total_val += take * lvl_paise
        if total_qty >= remaining_qty:
            break
    if total_qty <= 0:
        return None, 0, 0
    vwap = round_div(total_val, total_qty)
    slipped = adverse_price(vwap, side, spread_bps=0, slippage_bps=slippage_bps)
    if limit_paise is not None:
        slipped = min(slipped, limit_paise) if side == "BUY" else max(slipped, limit_paise)
    return slipped, total_qty, abs(slipped - vwap)


def evaluate_quote_execution(
    *,
    side: str,
    order_type: str,
    remaining_qty: int,
    limit_paise: int | None,
    trigger_paise: int | None,
    slippage_bps: int,
    tick: dict | None,
    segment_status: str | None,
    auth_error: str | None,
    holiday: bool,
    now: float,
    fixture: bool = False,
) -> dict:
    """Pure deterministic execution policy.
    Returns dict with keys:
      action: 'FILL' | 'WAIT' | 'REJECT'
      reason: str | None
      fill_price_paise: int | None
      fill_qty: int
      reference_price_paise: int | None
      slippage_paise: int
      quote_time: float | None
      data_source: str
    """
    if auth_error:
        return {"action": "REJECT", "reason": auth_error, "fill_price_paise": None, "fill_qty": 0,
                "reference_price_paise": None, "slippage_paise": 0, "quote_time": None, "data_source": "UNAVAILABLE"}
    if holiday:
        return {"action": "REJECT", "reason": "Market holiday: exchange cash session is closed",
                "fill_price_paise": None, "fill_qty": 0, "reference_price_paise": None, "slippage_paise": 0,
                "quote_time": None, "data_source": "CLOSED"}
    if not fixture and segment_status not in (None, "NORMAL_OPEN"):
        return {"action": "REJECT", "reason": f"Market closed ({segment_status})",
                "fill_price_paise": None, "fill_qty": 0, "reference_price_paise": None, "slippage_paise": 0,
                "quote_time": None, "data_source": "CLOSED"}
    if not tick or not isinstance(tick, dict):
        return {"action": "REJECT", "reason": "Market quote unavailable", "fill_price_paise": None, "fill_qty": 0,
                "reference_price_paise": None, "slippage_paise": 0, "quote_time": None, "data_source": "UNAVAILABLE"}
    source = tick.get("source", "UNAVAILABLE")
    if source not in ("LIVE", "SIMULATED"):
        return {"action": "REJECT", "reason": f"Stale or non-live quote ({source})",
                "fill_price_paise": None, "fill_qty": 0, "reference_price_paise": None, "slippage_paise": 0,
                "quote_time": tick.get("trade_time"), "data_source": source}
    price = tick.get("price")
    trade_time = tick.get("trade_time")
    if price is None or not isfinite(price) or price <= 0:
        return {"action": "REJECT", "reason": "Invalid market quote price",
                "fill_price_paise": None, "fill_qty": 0, "reference_price_paise": None, "slippage_paise": 0,
                "quote_time": trade_time, "data_source": source}
    if not fixture and (trade_time is None or not -5 <= now - trade_time <= STALE_SECONDS):
        return {"action": "REJECT", "reason": "Stale market quote (exceeded freshness limit)",
                "fill_price_paise": None, "fill_qty": 0, "reference_price_paise": None, "slippage_paise": 0,
                "quote_time": trade_time, "data_source": "STALE"}
    ref_paise = paise(price)
    upper = tick.get("upper_circuit")
    lower = tick.get("lower_circuit")
    if side == "BUY" and upper and isfinite(upper) and price >= upper:
        return {"action": "REJECT", "reason": f"Upper circuit limit reached ({upper:.2f})",
                "fill_price_paise": None, "fill_qty": 0, "reference_price_paise": ref_paise, "slippage_paise": 0,
                "quote_time": trade_time, "data_source": source}
    if side == "SELL" and lower and isfinite(lower) and price <= lower:
        return {"action": "REJECT", "reason": f"Lower circuit limit reached ({lower:.2f})",
                "fill_price_paise": None, "fill_qty": 0, "reference_price_paise": ref_paise, "slippage_paise": 0,
                "quote_time": trade_time, "data_source": source}

    vol = tick.get("volume")
    if vol is not None and vol <= 0:
        return {"action": "REJECT" if order_type == "MARKET" else "WAIT",
                "reason": "Insufficient liquidity (zero traded volume)",
                "fill_price_paise": None, "fill_qty": 0, "reference_price_paise": ref_paise, "slippage_paise": 0,
                "quote_time": trade_time, "data_source": source}

    # Trigger checks for STOP_LOSS / TARGET
    if order_type == "STOP_LOSS":
        if trigger_paise is None or trigger_paise <= 0:
            return {"action": "REJECT", "reason": "Stop-loss order requires a valid trigger price",
                    "fill_price_paise": None, "fill_qty": 0, "reference_price_paise": ref_paise, "slippage_paise": 0,
                    "quote_time": trade_time, "data_source": source}
        triggered = (ref_paise <= trigger_paise) if side == "SELL" else (ref_paise >= trigger_paise)
        if not triggered:
            return {"action": "WAIT", "reason": f"Waiting for stop trigger {trigger_paise / 100:.2f} (LTP {price:.2f})",
                    "fill_price_paise": None, "fill_qty": 0, "reference_price_paise": ref_paise, "slippage_paise": 0,
                    "quote_time": trade_time, "data_source": source}
    elif order_type == "TARGET":
        if trigger_paise is None or trigger_paise <= 0:
            return {"action": "REJECT", "reason": "Target order requires a valid trigger price",
                    "fill_price_paise": None, "fill_qty": 0, "reference_price_paise": ref_paise, "slippage_paise": 0,
                    "quote_time": trade_time, "data_source": source}
        triggered = (ref_paise >= trigger_paise) if side == "SELL" else (ref_paise <= trigger_paise)
        if not triggered:
            return {"action": "WAIT", "reason": f"Waiting for target trigger {trigger_paise / 100:.2f} (LTP {price:.2f})",
                    "fill_price_paise": None, "fill_qty": 0, "reference_price_paise": ref_paise, "slippage_paise": 0,
                    "quote_time": trade_time, "data_source": source}
    elif order_type == "LIMIT" and (limit_paise is None or limit_paise <= 0):
        return {"action": "REJECT", "reason": "Limit order requires a valid limit price",
                "fill_price_paise": None, "fill_qty": 0, "reference_price_paise": ref_paise, "slippage_paise": 0,
                "quote_time": trade_time, "data_source": source}

    # Walk market depth when provided
    depth = tick.get("depth")
    if depth:
        eff_limit = limit_paise if order_type == "LIMIT" else None
        fill_p, avail_q, slip_p = _walk_depth(depth, side, remaining_qty, eff_limit, slippage_bps)
        if not fill_p or not avail_q:
            if order_type == "LIMIT":
                return {"action": "WAIT", "reason": f"Waiting for liquidity within limit {limit_paise / 100:.2f}",
                        "fill_price_paise": None, "fill_qty": 0, "reference_price_paise": ref_paise, "slippage_paise": 0,
                        "quote_time": trade_time, "data_source": source}
            return {"action": "REJECT", "reason": "Insufficient liquidity in order book depth",
                    "fill_price_paise": None, "fill_qty": 0, "reference_price_paise": ref_paise, "slippage_paise": 0,
                    "quote_time": trade_time, "data_source": source}
        return {"action": "FILL", "reason": None, "fill_price_paise": fill_p, "fill_qty": min(remaining_qty, avail_q),
                "reference_price_paise": ref_paise, "slippage_paise": slip_p,
                "quote_time": trade_time, "data_source": source}

    # LTPC fallback with conservative modeled slippage
    spread_bps = int(round((tick.get("spread") or 0) * 10_000))
    spread_bps = max(0, min(200, spread_bps))
    exec_p = adverse_price(ref_paise, side, spread_bps=spread_bps, slippage_bps=slippage_bps)
    if order_type == "LIMIT":
        if side == "BUY":
            if ref_paise > limit_paise or exec_p > limit_paise:
                if ref_paise <= limit_paise:
                    exec_p = limit_paise  # clamp to limit, never fill BUY above limit
                else:
                    return {"action": "WAIT", "reason": f"Waiting for price <= limit {limit_paise / 100:.2f} (LTP {price:.2f})",
                            "fill_price_paise": None, "fill_qty": 0, "reference_price_paise": ref_paise, "slippage_paise": 0,
                            "quote_time": trade_time, "data_source": source}
        else:
            if ref_paise < limit_paise or exec_p < limit_paise:
                if ref_paise >= limit_paise:
                    exec_p = limit_paise  # clamp to limit, never fill SELL below limit
                else:
                    return {"action": "WAIT", "reason": f"Waiting for price >= limit {limit_paise / 100:.2f} (LTP {price:.2f})",
                            "fill_price_paise": None, "fill_qty": 0, "reference_price_paise": ref_paise, "slippage_paise": 0,
                            "quote_time": trade_time, "data_source": source}
    avail = tick.get("available_qty")
    if avail is not None:
        if avail <= 0:
            return {"action": "REJECT" if order_type == "MARKET" else "WAIT",
                    "reason": "Insufficient liquidity",
                    "fill_price_paise": None, "fill_qty": 0, "reference_price_paise": ref_paise, "slippage_paise": 0,
                    "quote_time": trade_time, "data_source": source}
        fill_qty = min(remaining_qty, int(avail))
    else:
        fill_qty = remaining_qty
    return {"action": "FILL", "reason": None, "fill_price_paise": exec_p, "fill_qty": fill_qty,
            "reference_price_paise": ref_paise, "slippage_paise": abs(exec_p - ref_paise),
            "quote_time": trade_time, "data_source": source}


def _symbol_tick_size(market, symbol: str) -> float:
    catalog = getattr(market, "catalog", None) if market is not None else None
    entry = catalog.get(symbol) if isinstance(catalog, dict) else None
    raw = entry.get("tick_size") if isinstance(entry, dict) else None
    if raw is None:
        return DEFAULT_TICK_SIZE
    tick_val, _ = normalize_tick_size(raw)
    return tick_val


def _validate_req_prices(req: PaperOrderRequest, *, tick_size: float | None = None) -> tuple[int | None, int | None, int | None, int | None]:
    lim_p = paise(req.limit_price) if req.limit_price is not None else None
    trg_p = paise(req.trigger_price) if req.trigger_price is not None else None
    stp_p = paise(req.stop_price) if req.stop_price is not None else None
    tgt_p = paise(req.target_price) if req.target_price is not None else None
    if req.order_type == "LIMIT" and (lim_p is None or lim_p <= 0):
        raise ValueError("Limit orders require a positive limit_price")
    if req.order_type in ("STOP_LOSS", "TARGET") and (trg_p is None or trg_p <= 0):
        raise ValueError(f"{req.order_type} orders require a positive trigger_price")
    if stp_p is not None and tgt_p is not None and stp_p >= tgt_p:
        raise ValueError("Stop-loss price must be below target price")
    if tick_size is not None:
        for label_name, val in (("limit_price", lim_p), ("trigger_price", trg_p),
                                ("stop_price", stp_p), ("target_price", tgt_p)):
            if val is not None:
                ok, err = validate_price_tick(val, tick_size)
                if not ok:
                    raise ValueError(f"Invalid {label_name}: {err}")
    return lim_p, trg_p, stp_p, tgt_p


def _extract_microstructure(tick: dict | None, segment_status: str | None, now: float) -> dict:
    """Return normalized market microstructure metadata without fabricating missing values."""
    if not tick or not isinstance(tick, dict):
        return {
            "ltp": None, "volume": None, "upper_circuit": None, "lower_circuit": None,
            "spread_bps": None, "quote_age_seconds": None, "segment_status": segment_status,
            "source": "UNAVAILABLE", "bid_top": None, "ask_top": None, "depth_levels": [],
        }
    raw_depth = tick.get("depth") or ()
    levels = []
    for lvl in raw_depth[:5]:
        if not isinstance(lvl, (tuple, list)) or len(lvl) < 4:
            continue
        bp, bq, ap, aq = lvl[:4]
        levels.append({
            "bid_price": float(bp) if bp and isfinite(bp) and bp > 0 else None,
            "bid_qty": int(bq) if bq and bq > 0 else 0,
            "ask_price": float(ap) if ap and isfinite(ap) and ap > 0 else None,
            "ask_qty": int(aq) if aq and aq > 0 else 0,
        })
    bid_top = next((x["bid_price"] for x in levels if x["bid_price"]), None)
    ask_top = next((x["ask_price"] for x in levels if x["ask_price"]), None)
    spread_bps = None
    if bid_top and ask_top and ask_top >= bid_top:
        spread_bps = round(2 * (ask_top - bid_top) / (ask_top + bid_top) * 10_000, 1)
    elif tick.get("spread") and isfinite(tick["spread"]) and tick["spread"] > 0:
        spread_bps = round(float(tick["spread"]) * 10_000, 1)
    tt = tick.get("trade_time")
    age = round(max(0.0, now - float(tt)), 1) if isinstance(tt, (int, float)) and isfinite(tt) else None
    price = tick.get("price")
    upper = tick.get("upper_circuit")
    lower = tick.get("lower_circuit")
    vol = tick.get("volume")
    return {
        "ltp": float(price) if isinstance(price, (int, float)) and isfinite(price) and price > 0 else None,
        "volume": int(vol) if isinstance(vol, (int, float)) and vol >= 0 else None,
        "upper_circuit": float(upper) if isinstance(upper, (int, float)) and isfinite(upper) and upper > 0 else None,
        "lower_circuit": float(lower) if isinstance(lower, (int, float)) and isfinite(lower) and lower > 0 else None,
        "spread_bps": spread_bps,
        "quote_age_seconds": age,
        "segment_status": segment_status,
        "source": tick.get("source", "UNAVAILABLE"),
        "bid_top": bid_top,
        "ask_top": ask_top,
        "depth_levels": levels,
    }


def preview_paper_order(store, market, req: PaperOrderRequest, *, fixture: bool = False, now: float | None = None) -> dict:
    now = time() if now is None else now
    symbol = req.symbol.strip().upper()
    tick_size = _symbol_tick_size(market, symbol)
    lim_p, trg_p, stp_p, tgt_p = _validate_req_prices(req, tick_size=tick_size)
    tick, seg_status, auth_err, holiday = _market_quote(market, symbol, fixture=fixture, now=now)
    ev = evaluate_quote_execution(
        side=req.side, order_type=req.order_type, remaining_qty=req.quantity,
        limit_paise=lim_p, trigger_paise=trg_p, slippage_bps=req.slippage_bps,
        tick=tick, segment_status=seg_status, auth_error=auth_err, holiday=holiday,
        now=now, fixture=fixture,
    )
    est_price_paise = ev["fill_price_paise"] or lim_p or trg_p or ev["reference_price_paise"]
    fees_paise = 0
    breakdown = {}
    net_paise = None
    available_cash_paise = None
    risk_reward = None
    position_sizing = None
    if est_price_paise and est_price_paise > 0:
        gross = est_price_paise * req.quantity
        instrument = None
        if not fixture and tick and tick.get("source") == "LIVE" and req.side == "BUY":
            try:
                instrument = market.fee_instrument(symbol, tick)
            except Exception:  # noqa: BLE001
                instrument = None
        with store.connect() as conn:
            from backend.rotation import cash_reserved

            terms = paper_order_terms(conn, symbol, instrument, managed=not fixture, session=open_session(conn))
            day = day_key(int(now))
            charges = paper_charges(conn, terms, day, req.side, gross)
            fees_paise = charges.total
            breakdown = {k: v for k, v in charges.__dict__.items() if v}
            cash = paise(conn.execute("SELECT value FROM settings WHERE key='cash'").fetchone()[0])
            invested = int(conn.execute("SELECT COALESCE(SUM(cost_paise),0) FROM positions").fetchone()[0] or 0)
            available_cash_paise = cash - cash_reserved(conn) - pending_reserved_paise(conn)
            equity_paise = max(0, cash + invested)

            exit_side = "SELL" if req.side == "BUY" else "BUY"
            exit_fees_paise = paper_charges(conn, terms, day, exit_side, gross).total
            round_trip_fees_paise = fees_paise + exit_fees_paise
            risk_per_share_paise = abs(est_price_paise - stp_p) if stp_p is not None else None
            reward_per_share_paise = abs(tgt_p - est_price_paise) if tgt_p is not None else None

            if stp_p is not None or tgt_p is not None:
                be_paise = (
                    round_div(gross + round_trip_fees_paise, req.quantity)
                    if req.side == "BUY"
                    else round_div(max(0, gross - round_trip_fees_paise), req.quantity)
                )
                max_loss_paise = (
                    risk_per_share_paise * req.quantity + round_trip_fees_paise
                    if risk_per_share_paise is not None
                    else None
                )
                potential_profit_paise = (
                    max(0, reward_per_share_paise * req.quantity - round_trip_fees_paise)
                    if reward_per_share_paise is not None
                    else None
                )
                rr_ratio = (
                    round(reward_per_share_paise / risk_per_share_paise, 2)
                    if risk_per_share_paise and reward_per_share_paise is not None and risk_per_share_paise > 0
                    else None
                )
                risk_reward = {
                    "breakeven_price": be_paise / 100,
                    "round_trip_fees_paise": round_trip_fees_paise,
                    "risk_per_share_paise": risk_per_share_paise,
                    "reward_per_share_paise": reward_per_share_paise,
                    "max_loss_paise": max_loss_paise,
                    "potential_profit_paise": potential_profit_paise,
                    "risk_pct_of_equity": (
                        round(100 * max_loss_paise / equity_paise, 2)
                        if max_loss_paise is not None and equity_paise > 0
                        else None
                    ),
                    "rr_ratio": rr_ratio,
                }

            budget_paise = min(max(0, available_cash_paise), PAPER_BUY_CAP * 100)
            max_qty = min(10_000, budget_paise // est_price_paise)
            while max_qty > 0:
                g_try = max_qty * est_price_paise
                if g_try + paper_charges(conn, terms, day, "BUY", g_try).total <= budget_paise:
                    break
                max_qty -= 1
            suggested_1pct = (
                min(max_qty, max(1, (equity_paise // 100) // risk_per_share_paise))
                if max_qty > 0 and risk_per_share_paise and risk_per_share_paise > 0 and equity_paise > 0
                else None
            )
            position_sizing = {
                "max_affordable_qty": max_qty,
                "suggested_qty_1pct_risk": suggested_1pct,
                "equity_paise": equity_paise,
                "buy_cap_paise": PAPER_BUY_CAP * 100,
            }
        net_paise = gross + fees_paise if req.side == "BUY" else gross - fees_paise
    return {
        "order_category": "PAPER_ORDER",
        "real_broker_order": False,
        "symbol": symbol,
        "side": req.side,
        "order_type": req.order_type,
        "quantity": req.quantity,
        "action": ev["action"],
        "reason": ev["reason"],
        "data_source": ev["data_source"],
        "quote_time": ev["quote_time"],
        "reference_price": ev["reference_price_paise"] / 100 if ev["reference_price_paise"] else None,
        "estimated_fill_price": est_price_paise / 100 if est_price_paise else None,
        "slippage_bps": req.slippage_bps,
        "slippage_paise_per_share": ev["slippage_paise"],
        "estimated_fill_qty": ev["fill_qty"] if ev["action"] == "FILL" else 0,
        "fees_paise": fees_paise,
        "fee_breakdown_paise": breakdown,
        "net_paise": net_paise,
        "available_cash_paise": available_cash_paise,
        "market_microstructure": _extract_microstructure(tick, seg_status, now),
        "risk_reward": risk_reward,
        "position_sizing": position_sizing,
    }


def _record_rejected(conn, order_id, symbol, req, lim_p, trg_p, stp_p, tgt_p, reason, now_int, session_id):
    conn.execute(
        """INSERT OR IGNORE INTO paper_pending_orders(
               id,symbol,exchange,side,order_type,quantity,filled_quantity,remaining_quantity,
               limit_price_paise,trigger_price_paise,slippage_bps,state,reserved_paise,
               created_at,updated_at,reason,fills_json,plan_id,stop_paise,target_paise,session_id
           ) VALUES(?,?,?,?,?,?,0,?,?,?,?, 'REJECTED', 0, ?, ?, ?, '[]', ?, ?, ?, ?)""",
        (order_id, symbol, "BSE" if symbol.startswith("BSE:") else "NSE",
         req.side, req.order_type, req.quantity, req.quantity, lim_p, trg_p, req.slippage_bps,
         now_int, now_int, reason[:300], req.plan_id, stp_p, tgt_p, session_id),
    )


def submit_paper_order(
    store,
    market,
    req: PaperOrderRequest,
    *,
    fixture: bool = False,
    now: float | None = None,
    require_manual_authorization: bool = False,
    require_trade_plan: bool = False,
    instrument=None,
    issuer: str | None = None,
) -> dict:
    """Create and (if immediately executable) fill a simulated paper order atomically."""
    now = time() if now is None else now
    now_int = int(now)
    symbol = req.symbol.strip().upper()
    order_id = (req.request_id or str(uuid4())).strip()
    tick_size = _symbol_tick_size(market, symbol)
    lim_p, trg_p, stp_p, tgt_p = _validate_req_prices(req, tick_size=tick_size)

    # Check idempotency before touching market or ledger
    with store.connect() as conn:
        init(conn)
        existing = conn.execute("SELECT * FROM paper_pending_orders WHERE id=?", (order_id,)).fetchone()
        if existing is not None:
            if (existing["symbol"], existing["side"], existing["order_type"], existing["quantity"]) != (
                symbol, req.side, req.order_type, req.quantity
            ):
                raise ValueError("Order request ID already used for a different order")
            return _row_to_dict(existing)

    tick, seg_status, auth_err, holiday = _market_quote(market, symbol, fixture=fixture, now=now)
    ev = evaluate_quote_execution(
        side=req.side, order_type=req.order_type, remaining_qty=req.quantity,
        limit_paise=lim_p, trigger_paise=trg_p, slippage_bps=req.slippage_bps,
        tick=tick, segment_status=seg_status, auth_error=auth_err, holiday=holiday,
        now=now, fixture=fixture,
    )
    if not fixture and instrument is None and req.side == "BUY" and tick and tick.get("source") == "LIVE":
        instrument = market.fee_instrument(symbol, tick)
        issuer = issuer or instrument.isin

    with store.connect() as conn:
        init(conn)
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute("SELECT * FROM paper_pending_orders WHERE id=?", (order_id,)).fetchone()
        if existing is not None:
            if (existing["symbol"], existing["side"], existing["order_type"], existing["quantity"]) != (
                symbol, req.side, req.order_type, req.quantity
            ):
                raise ValueError("Order request ID already used for a different order")
            return _row_to_dict(existing)

        session = open_session(conn)
        sess_id = session["id"] if session else None

        if ev["action"] == "REJECT":
            _record_rejected(conn, order_id, symbol, req, lim_p, trg_p, stp_p, tgt_p, ev["reason"], now_int, sess_id)
            store.audit("paper_order_rejected", {"id": order_id, "symbol": symbol, "side": req.side,
                                                 "order_type": req.order_type, "reason": ev["reason"]}, conn)
            conn.commit()
            raise ValueError(ev["reason"])

        if req.side == "SELL":
            held = conn.execute("SELECT quantity FROM positions WHERE symbol=?", (symbol,)).fetchone()
            held_qty = held[0] if held else 0
            reserved_qty = pending_sell_reserved_qty(conn, symbol)
            try:
                rot_reserved = int(conn.execute(
                    "SELECT COALESCE(SUM(quantity),0) FROM paper_rotations "
                    "WHERE source_symbol=? AND status='EXIT_RESERVED'",
                    (symbol,),
                ).fetchone()[0] or 0)
            except sqlite3.OperationalError:
                rot_reserved = 0
            reserved_qty += rot_reserved
            if req.quantity > held_qty - reserved_qty:
                reason = f"Cannot sell more than available held quantity ({held_qty - reserved_qty} free of {held_qty})"
                _record_rejected(conn, order_id, symbol, req, lim_p, trg_p, stp_p, tgt_p, reason, now_int, sess_id)
                store.audit("paper_order_rejected", {"id": order_id, "symbol": symbol, "side": "SELL", "reason": reason}, conn)
                conn.commit()
                raise ValueError(reason)

        if ev["action"] == "WAIT":
            if req.side == "BUY":
                from backend.core import pre_trade_buy_guard

                res_price = lim_p or trg_p or ev["reference_price_paise"]
                if not res_price or res_price <= 0:
                    raise ValueError("Invalid price for pending order reservation")
                terms = paper_order_terms(conn, symbol, instrument, managed=not fixture, session=session)
                gross = res_price * req.quantity
                fees = paper_charges(conn, terms, day_key(now_int), "BUY", gross).total
                reserve = gross + fees
                try:
                    pre_trade_buy_guard(
                        conn, symbol, now=now_int, price_paise=res_price, total_cost_paise=reserve,
                        issuer=issuer, session=session,
                        require_manual_authorization=require_manual_authorization,
                        require_trade_plan=require_trade_plan,
                        trade_plan_id=req.plan_id, quantity=req.quantity, terms=terms,
                        autonomous=False, check_position_cap=False, check_daily_loss=True, check_investor=True,
                    )
                except ValueError as err:
                    _record_rejected(conn, order_id, symbol, req, lim_p, trg_p, stp_p, tgt_p, str(err), now_int, sess_id)
                    store.audit("paper_order_rejected", {"id": order_id, "symbol": symbol, "side": "BUY", "reason": str(err)}, conn)
                    conn.commit()
                    raise
            else:
                reserve = 0
            expires_at = now_int + req.ttl_seconds
            conn.execute(
                """INSERT INTO paper_pending_orders(
                       id,symbol,instrument_key,exchange,side,order_type,quantity,filled_quantity,remaining_quantity,
                       limit_price_paise,trigger_price_paise,slippage_bps,state,reserved_paise,expires_at,
                       created_at,updated_at,reason,fills_json,plan_id,stop_paise,target_paise,session_id,issuer,
                       require_manual_auth,require_trade_plan
                   ) VALUES(?,?,?,?,?,?,?,0,?,?,?,?, 'PENDING', ?, ?, ?, ?, ?, '[]', ?, ?, ?, ?, ?, ?, ?)""",
                (order_id, symbol, (tick or {}).get("instrument_key"),
                 "BSE" if symbol.startswith("BSE:") else "NSE",
                 req.side, req.order_type, req.quantity, req.quantity, lim_p, trg_p, req.slippage_bps,
                 reserve, expires_at, now_int, now_int, ev["reason"], req.plan_id, stp_p, tgt_p, sess_id, issuer,
                 int(bool(require_manual_authorization)), int(bool(require_trade_plan))),
            )
            store.audit("paper_order_placed", {"id": order_id, "symbol": symbol, "side": req.side,
                                               "order_type": req.order_type, "quantity": req.quantity,
                                               "reserved_paise": reserve, "expires_at": expires_at}, conn)
            row = conn.execute("SELECT * FROM paper_pending_orders WHERE id=?", (order_id,)).fetchone()
            return _row_to_dict(row)

        # ev["action"] == "FILL"
        fill_qty = ev["fill_qty"]
        fill_paise = ev["fill_price_paise"]
        if req.side == "BUY":
            from backend.rotation import cash_reserved

            terms = paper_order_terms(conn, symbol, instrument, managed=not fixture, session=session)
            gross = fill_paise * fill_qty
            fees = paper_charges(conn, terms, day_key(now_int), "BUY", gross).total
            cash = paise(conn.execute("SELECT value FROM settings WHERE key='cash'").fetchone()[0])
            already_reserved = cash_reserved(conn) + pending_reserved_paise(conn)
            if gross + fees > cash - already_reserved:
                reason = "Insufficient paper cash (accounting for pending BUY reservations)"
                _record_rejected(conn, order_id, symbol, req, lim_p, trg_p, stp_p, tgt_p, reason, now_int, sess_id)
                store.audit("paper_order_rejected", {"id": order_id, "symbol": symbol, "side": "BUY", "reason": reason}, conn)
                conn.commit()
                raise ValueError(reason)
        slice_id = f"{order_id}:fill:1"
        try:
            filled = commit_paper_fill(
                store, conn, symbol, req.side, fill_qty, fill_paise, slice_id,
                issuer=issuer, session_id=sess_id,
                require_manual_authorization=require_manual_authorization,
                instrument=instrument, quote_observed_at=ev["quote_time"],
                trade_plan_id=req.plan_id, require_trade_plan=require_trade_plan,
                emergency_exit=req.emergency_exit_confirmed,
            )
        except EmergencyStopConfirmRequired:
            raise
        except ValueError as err:
            conn.rollback()
            with store.connect() as c2:
                init(c2)
                c2.execute("BEGIN IMMEDIATE")
                _record_rejected(c2, order_id, symbol, req, lim_p, trg_p, stp_p, tgt_p, str(err), now_int, sess_id)
                store.audit("paper_order_rejected", {"id": order_id, "symbol": symbol, "side": req.side, "reason": str(err)}, c2)
            raise

        remaining = req.quantity - fill_qty
        state = "FILLED" if remaining == 0 else "PARTIALLY_FILLED"
        reserve = 0
        if remaining > 0 and req.side == "BUY":
            rem_price = lim_p or fill_paise
            terms = paper_order_terms(conn, symbol, instrument, managed=not fixture, session=session)
            rem_gross = rem_price * remaining
            reserve = rem_gross + paper_charges(conn, terms, day_key(now_int), "BUY", rem_gross).total
        if remaining == 0:
            _attach_protection_if_configured(conn, symbol, req.side, stp_p, tgt_p)
        fills = [{**filled, "slice_id": slice_id, "price_paise": fill_paise, "fee_paise": paise(filled["fee"]),
                  "slippage_paise_per_share": ev["slippage_paise"], "data_source": ev["data_source"], "at": now_int}]
        conn.execute(
            """INSERT INTO paper_pending_orders(
                   id,symbol,instrument_key,exchange,side,order_type,quantity,filled_quantity,remaining_quantity,
                   limit_price_paise,trigger_price_paise,slippage_bps,state,reserved_paise,expires_at,
                   created_at,updated_at,reason,fills_json,plan_id,stop_paise,target_paise,session_id,issuer,
                   require_manual_auth,require_trade_plan
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (order_id, symbol, (tick or {}).get("instrument_key"),
             "BSE" if symbol.startswith("BSE:") else "NSE",
             req.side, req.order_type, req.quantity, fill_qty, remaining,
             lim_p, trg_p, req.slippage_bps, state, reserve, now_int + req.ttl_seconds if remaining else None,
             now_int, now_int, None if remaining == 0 else f"Partially filled ({fill_qty}/{req.quantity}); awaiting liquidity",
             json.dumps(fills), req.plan_id, stp_p, tgt_p, sess_id, issuer,
             int(bool(require_manual_authorization)), int(bool(require_trade_plan))),
        )
        if state == "PARTIALLY_FILLED":
            store.audit("paper_order_partial_fill", {"id": order_id, "symbol": symbol, "filled": fill_qty,
                                                     "remaining": remaining, "price": fill_paise / 100}, conn)
        row = conn.execute("SELECT * FROM paper_pending_orders WHERE id=?", (order_id,)).fetchone()
        return _row_to_dict(row)


def evaluate_pending_orders(store, market, *, fixture: bool = False, now: float | None = None) -> list[dict]:
    """Evaluate all PENDING / PARTIALLY_FILLED paper orders against current quotes; expire overdue ones."""
    now = time() if now is None else now
    now_int = int(now)
    with store.connect() as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='paper_pending_orders'").fetchone():
            return []
        rows = conn.execute(
            "SELECT * FROM paper_pending_orders WHERE state IN ('PENDING','PARTIALLY_FILLED') ORDER BY created_at"
        ).fetchall()
    updated = []
    for row in rows:
        order_id = row["id"]
        if row["expires_at"] is not None and row["expires_at"] <= now_int:
            with store.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    "UPDATE paper_pending_orders SET state='EXPIRED', reserved_paise=0, updated_at=?, "
                    "reason='Order expired before fill' WHERE id=? AND state IN ('PENDING','PARTIALLY_FILLED')",
                    (now_int, order_id),
                )
                if cur.rowcount:
                    if row["filled_quantity"] > 0:
                        _attach_protection_if_configured(conn, row["symbol"], row["side"], row["stop_paise"], row["target_paise"])
                    store.audit("paper_order_expired", {"id": order_id, "symbol": row["symbol"]}, conn)
                    updated.append(_row_to_dict(conn.execute("SELECT * FROM paper_pending_orders WHERE id=?", (order_id,)).fetchone()))
            continue
        tick, seg_status, auth_err, holiday = _market_quote(market, row["symbol"], fixture=fixture, now=now)
        ev = evaluate_quote_execution(
            side=row["side"], order_type=row["order_type"], remaining_qty=row["remaining_quantity"],
            limit_paise=row["limit_price_paise"], trigger_paise=row["trigger_price_paise"],
            slippage_bps=row["slippage_bps"], tick=tick, segment_status=seg_status,
            auth_error=auth_err, holiday=holiday, now=now, fixture=fixture,
        )
        if ev["action"] != "FILL" or ev["fill_qty"] <= 0:
            continue
        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            fresh = conn.execute("SELECT * FROM paper_pending_orders WHERE id=?", (order_id,)).fetchone()
            if not fresh or fresh["state"] not in OPEN_STATES:
                continue
            fills = json.loads(fresh["fills_json"] or "[]")
            fill_qty = min(ev["fill_qty"], fresh["remaining_quantity"])
            slice_id = f"{order_id}:fill:{len(fills) + 1}"
            # Duplicate-fill protection: skip if this slice was already committed
            if conn.execute("SELECT 1 FROM order_requests WHERE request_id=?", (slice_id,)).fetchone():
                continue
            try:
                from backend.core import pre_trade_buy_guard

                req_auth = bool(fresh["require_manual_auth"]) if "require_manual_auth" in fresh.keys() else False
                req_plan = bool(fresh["require_trade_plan"]) if "require_trade_plan" in fresh.keys() else False
                cur_sess = open_session(conn)
                instrument = None
                if not fixture and fresh["side"] == "BUY" and tick and tick.get("source") == "LIVE":
                    instrument = market.fee_instrument(fresh["symbol"], tick)
                if fresh["side"] == "BUY":
                    terms = paper_order_terms(conn, fresh["symbol"], instrument, managed=not fixture, session=cur_sess)
                    gross = ev["fill_price_paise"] * fill_qty
                    fees = paper_charges(conn, terms, day_key(now_int), "BUY", gross).total
                    pre_trade_buy_guard(
                        conn, fresh["symbol"], now=now_int, price_paise=ev["fill_price_paise"],
                        total_cost_paise=gross + fees, issuer=fresh["issuer"], session=cur_sess,
                        require_manual_authorization=req_auth, require_trade_plan=req_plan,
                        trade_plan_id=fresh["plan_id"], quantity=fill_qty, terms=terms,
                        autonomous=False, exempt_pending_id=order_id,
                        check_position_cap=False, check_daily_loss=True, check_investor=True,
                    )
                filled = commit_paper_fill(
                    store, conn, fresh["symbol"], fresh["side"], fill_qty, ev["fill_price_paise"], slice_id,
                    issuer=fresh["issuer"], session_id=fresh["session_id"], instrument=instrument,
                    quote_observed_at=ev["quote_time"],
                    require_manual_authorization=req_auth,
                    require_trade_plan=req_plan,
                    trade_plan_id=fresh["plan_id"],
                    exempt_pending_id=order_id,
                )
            except ValueError as err:
                conn.execute("UPDATE paper_pending_orders SET updated_at=?, reason=? WHERE id=?",
                             (now_int, str(err)[:300], order_id))
                continue
            new_filled = fresh["filled_quantity"] + fill_qty
            new_remaining = fresh["remaining_quantity"] - fill_qty
            new_state = "FILLED" if new_remaining == 0 else "PARTIALLY_FILLED"
            new_reserve = 0
            if new_remaining > 0 and fresh["side"] == "BUY":
                rem_price = fresh["limit_price_paise"] or ev["fill_price_paise"]
                terms = paper_order_terms(conn, fresh["symbol"], instrument, managed=not fixture, session=open_session(conn))
                rem_gross = rem_price * new_remaining
                new_reserve = rem_gross + paper_charges(conn, terms, day_key(now_int), "BUY", rem_gross).total
            if new_remaining == 0:
                _attach_protection_if_configured(conn, fresh["symbol"], fresh["side"], fresh["stop_paise"], fresh["target_paise"])
            fills.append({**filled, "slice_id": slice_id, "price_paise": ev["fill_price_paise"],
                          "fee_paise": paise(filled["fee"]), "slippage_paise_per_share": ev["slippage_paise"],
                          "data_source": ev["data_source"], "at": now_int})
            conn.execute(
                "UPDATE paper_pending_orders SET filled_quantity=?, remaining_quantity=?, state=?, reserved_paise=?, "
                "updated_at=?, reason=?, fills_json=? WHERE id=?",
                (new_filled, new_remaining, new_state, new_reserve, now_int,
                 None if new_remaining == 0 else f"Partially filled ({new_filled}/{fresh['quantity']})",
                 json.dumps(fills), order_id),
            )
            if new_state == "PARTIALLY_FILLED":
                store.audit("paper_order_partial_fill", {"id": order_id, "symbol": fresh["symbol"],
                                                         "filled": new_filled, "remaining": new_remaining}, conn)
            updated.append(_row_to_dict(conn.execute("SELECT * FROM paper_pending_orders WHERE id=?", (order_id,)).fetchone()))
    return updated


def cancel_paper_order(store, order_id: str, *, reason: str = "Cancelled by user", now: float | None = None) -> dict:
    now_int = int(time() if now is None else now)
    with store.connect() as conn:
        init(conn)
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM paper_pending_orders WHERE id=?", (order_id,)).fetchone()
        if row is None:
            raise KeyError("Paper order not found")
        if row["state"] == "CANCELLED":
            return _row_to_dict(row)
        if row["state"] not in OPEN_STATES:
            raise ValueError(f"Cannot cancel order in state {row['state']}")
        conn.execute(
            "UPDATE paper_pending_orders SET state='CANCELLED', reserved_paise=0, updated_at=?, reason=? WHERE id=?",
            (now_int, reason[:300], order_id),
        )
        if row["filled_quantity"] > 0:
            _attach_protection_if_configured(conn, row["symbol"], row["side"], row["stop_paise"], row["target_paise"])
        store.audit("paper_order_cancelled", {"id": order_id, "symbol": row["symbol"], "reason": reason}, conn, actor="user")
        return _row_to_dict(conn.execute("SELECT * FROM paper_pending_orders WHERE id=?", (order_id,)).fetchone())


def paper_orders_router(current_store, market, fixture_mode) -> APIRouter:
    router = APIRouter(prefix="/api/paper-orders")

    @router.get("")
    def get_orders(request: Request, limit: int = Query(50, ge=1, le=200)):
        localhost_settings(request)
        with current_store().connect() as conn:
            return {"orders": list_paper_orders(conn, limit=limit), "real_broker_order_available": False}

    @router.get("/quote/{symbol}")
    def quote_snapshot_for_ticket(symbol: str, request: Request):
        localhost_settings(request)
        sym = symbol.strip().upper()
        if not sym or len(sym) > 80:
            raise HTTPException(422, "Invalid symbol")
        fixture = fixture_mode()
        now = time()
        tick, seg_status, auth_err, holiday = _market_quote(market, sym, fixture=fixture, now=now)
        micro = _extract_microstructure(tick, seg_status, now)
        if auth_err:
            source = "UNAVAILABLE"
        elif holiday or (not fixture and seg_status not in (None, "NORMAL_OPEN")):
            source = "CLOSED"
        elif not tick:
            source = "UNAVAILABLE"
        elif not fixture and (micro["quote_age_seconds"] is None or micro["quote_age_seconds"] > STALE_SECONDS):
            source = "STALE"
        else:
            source = micro["source"]
        with current_store().connect() as conn:
            from backend.rotation import cash_reserved

            held = conn.execute("SELECT quantity FROM positions WHERE symbol=?", (sym,)).fetchone()
            held_qty = int(held[0]) if held else 0
            cash = paise(conn.execute("SELECT value FROM settings WHERE key='cash'").fetchone()[0])
            free_cash = cash - cash_reserved(conn) - pending_reserved_paise(conn)
        return {
            "symbol": sym,
            "exchange": "BSE" if sym.startswith("BSE:") else "NSE",
            "data_source": source,
            "auth_error": auth_err,
            "holiday": holiday,
            "segment_status": seg_status,
            "microstructure": micro,
            "held_quantity": held_qty,
            "available_cash_paise": free_cash,
            "buy_cap_paise": PAPER_BUY_CAP * 100,
            "real_broker_order_available": False,
        }

    @router.post("/preview")
    def preview(body: PaperOrderRequest, request: Request):
        localhost_settings(request)
        try:
            return preview_paper_order(current_store(), market, body, fixture=fixture_mode())
        except ValueError as err:
            raise HTTPException(422, str(err)) from None

    @router.post("")
    def submit(body: PaperOrderRequest, request: Request):
        localhost_settings(request)
        fixture = fixture_mode()
        if not body.request_id and not fixture:
            raise HTTPException(422, "request_id is required so retries cannot duplicate paper orders")
        try:
            return submit_paper_order(
                current_store(), market, body, fixture=fixture,
                require_manual_authorization=not fixture,
                require_trade_plan=not fixture,
            )
        except EmergencyStopConfirmRequired as exc:
            raise HTTPException(409, exc.detail) from None
        except ValueError as err:
            raise HTTPException(422, str(err)) from None

    @router.post("/{order_id}/cancel")
    def cancel(order_id: str, request: Request):
        localhost_settings(request)
        try:
            return cancel_paper_order(current_store(), order_id)
        except KeyError as err:
            raise HTTPException(404, str(err)) from None
        except ValueError as err:
            raise HTTPException(422, str(err)) from None

    return router
