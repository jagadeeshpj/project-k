"""Read-only Portfolio Guardian view: paper positions joined with protection, entry context and sector."""
from fastapi import APIRouter, Request

from backend.core import snapshot
from backend.upstox_routes import localhost_settings


def guardian_router(current_store, market):
    router = APIRouter(prefix="/api/guardian")

    @router.get("/positions")
    def positions(request: Request):
        localhost_settings(request)
        store = current_store()
        account = snapshot(store, market.quote_snapshot()[0])
        with market.lock:
            catalog = {symbol: item.get("instrument_key") for symbol, item in market.catalog.items()}
            labels = {symbol: item.get("sector") for symbol, item in market.catalog.items()}
        with store.connect() as conn:
            sectors = dict(conn.execute("SELECT instrument_key,sector FROM instrument_sectors"))
            rows = []
            for p in account["positions"]:
                symbol = p["symbol"]
                policy = conn.execute("SELECT stop,target FROM managed_positions WHERE symbol=?", (symbol,)).fetchone()
                terms = conn.execute("SELECT origin,created FROM paper_position_terms WHERE symbol=?", (symbol,)).fetchone()
                first = conn.execute("SELECT MIN(created_at) FROM orders WHERE symbol=? AND side='BUY' AND status='FILLED'",
                                     (symbol,)).fetchone()[0]
                plan = conn.execute("""SELECT t.reason,t.score FROM paper_trade_plans t JOIN orders o ON o.id=t.order_id
                                       WHERE t.symbol=? ORDER BY o.id DESC LIMIT 1""", (symbol,)).fetchone()
                decision = conn.execute("""SELECT d.id,d.action,d.score FROM decisions d WHERE d.symbol=?
                                           ORDER BY d.id DESC LIMIT 1""", (symbol,)).fetchone()
                rows.append({"symbol": symbol, "quantity": p["quantity"], "average_price": p["average_price"], "mark": p["mark"],
                             "opened_at": first, "origin": terms["origin"] if terms else None,
                             "stop": policy["stop"] if policy else None, "target": policy["target"] if policy else None,
                             "thesis": plan["reason"] if plan and plan["reason"] else None,
                             "decision": dict(decision) if decision else None,
                             "sector": sectors.get(catalog.get(symbol)) or labels.get(symbol)})
        return {"positions": rows, "cash": account["cash"], "reserved_cash_paise": account["reserved_cash_paise"],
                "available_cash_paise": account["available_cash_paise"], "market_value": account["market_value"],
                "equity": account["equity"], "emergency_stop": account["emergency_stop"]}

    return router
