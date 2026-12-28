"""Read-only Portfolio Guardian view: paper positions joined with protection, entry context, P&L, orders, and reconciliation."""
import json
import sqlite3
from time import time
from fastapi import APIRouter, Request

from backend import daily_loss, paper_execution
from backend.cash_equity_costs import compute_r_multiple
from backend.core import STARTING_CAPITAL, snapshot, verify_audit_chain
from backend.lifecycle import day_key, paise, reconcile
from backend.upstox import load_settings as load_market_settings
from backend.upstox_routes import localhost_settings


def guardian_router(current_store, market):
    router = APIRouter(prefix="/api/guardian")

    @router.get("/positions")
    def positions(request: Request):
        localhost_settings(request)
        store = current_store()
        now = time()
        today = day_key(int(now))
        quotes, q_overall = market.quote_snapshot()
        pos_marks = None
        if hasattr(market, "position_marks"):
            with store.connect() as conn:
                held_syms = [r[0] for r in conn.execute("SELECT symbol FROM positions WHERE quantity>0 ORDER BY symbol")]
            if held_syms:
                pos_marks = market.position_marks(held_syms)
        account = snapshot(store, quotes, position_marks=pos_marks)
        with market.lock:
            catalog = {symbol: item.get("instrument_key") for symbol, item in market.catalog.items()}
            labels = {symbol: item.get("sector") for symbol, item in market.catalog.items()}
            segments = dict(market.segments)
            conn_state = market.connection
            last_quote_at = market.last_tick or market.last_rest_quote_at
        try:
            ms = market.status(load_market_settings(store))
        except Exception:  # noqa: BLE001
            ms = {}
        token_status = ms.get("token_status")
        if ms.get("market_data") == "SIMULATED":
            data_mode = "SIMULATED"
        elif conn_state == "CONNECTED" and q_overall == "LIVE":
            data_mode = "LIVE MARKET DATA"
        elif token_status == "EXPIRED" or conn_state == "AUTH_FAILED":
            data_mode = "HISTORICAL / AUTH EXPIRED"
        else:
            data_mode = "HISTORICAL DATA"

        with store.connect() as conn:
            sectors = dict(conn.execute("SELECT instrument_key,sector FROM instrument_sectors"))
            rows = []
            total_cost_paise = 0
            unrealized_total = 0
            all_marked = bool(account["positions"])
            marks = {}
            for p in account["positions"]:
                symbol = p["symbol"]
                policy = conn.execute("SELECT stop,target FROM managed_positions WHERE symbol=?", (symbol,)).fetchone()
                terms = conn.execute("SELECT origin,created FROM paper_position_terms WHERE symbol=?", (symbol,)).fetchone()
                first = conn.execute("SELECT MIN(created_at) FROM orders WHERE symbol=? AND side='BUY' AND status='FILLED'",
                                     (symbol,)).fetchone()[0]
                opening_buy = conn.execute(
                    """SELECT o.fee_paise, s.details AS sizing
                       FROM orders o
                       LEFT JOIN paper_order_sizing s ON s.order_id=o.id
                       WHERE o.symbol=? AND o.side='BUY' AND o.status='FILLED'
                       ORDER BY o.id ASC LIMIT 1""",
                    (symbol,),
                ).fetchone()
                plan = conn.execute("""SELECT t.reason,t.score FROM paper_trade_plans t JOIN orders o ON o.id=t.order_id
                                       WHERE t.symbol=? ORDER BY o.id DESC LIMIT 1""", (symbol,)).fetchone()
                decision = conn.execute("""SELECT d.id,d.action,d.score FROM decisions d WHERE d.symbol=?
                                           ORDER BY d.id DESC LIMIT 1""", (symbol,)).fetchone()
                cost_p = p.get("cost_paise") if p.get("cost_paise") is not None else round(p["quantity"] * p["average_price"] * 100)
                total_cost_paise += cost_p
                unrl = None
                if p["mark"] is not None:
                    marks[symbol] = paise(p["mark"])
                    unrl = p["quantity"] * paise(p["mark"]) - cost_p
                    unrealized_total += unrl
                else:
                    all_marked = False
                stop_val = policy["stop"] if policy else None
                target_val = policy["target"] if policy else None
                rr_info = None
                if stop_val is not None or target_val is not None:
                    ref_entry = p["average_price"]
                    risk_dist = (ref_entry - stop_val) if (stop_val is not None and ref_entry > stop_val) else None
                    stop_dist_pct = (
                        round(100 * (p["mark"] - stop_val) / p["mark"], 2)
                        if (stop_val is not None and p["mark"] and p["mark"] > 0)
                        else None
                    )
                    target_dist_pct = (
                        round(100 * (target_val - p["mark"]) / p["mark"], 2)
                        if (target_val is not None and p["mark"] and p["mark"] > 0)
                        else None
                    )
                    rr_ratio = (
                        round((target_val - ref_entry) / risk_dist, 2)
                        if (target_val is not None and risk_dist and risk_dist > 0 and target_val > ref_entry)
                        else None
                    )
                    r_mult_gross = (
                        round((p["mark"] - ref_entry) / risk_dist, 2)
                        if (p["mark"] is not None and risk_dist and risk_dist > 0)
                        else None
                    )
                    entry_fee_paise = (
                        int(opening_buy["fee_paise"])
                        if (opening_buy and opening_buy["fee_paise"] is not None)
                        else 0
                    )
                    net_risk_paise = None
                    if opening_buy and opening_buy["sizing"]:
                        try:
                            sizing_data = json.loads(opening_buy["sizing"])
                            raw_net_risk = sizing_data.get("net_risk_paise")
                            if isinstance(raw_net_risk, (int, float)) and raw_net_risk > 0:
                                net_risk_paise = int(raw_net_risk)
                        except (ValueError, TypeError, AttributeError):
                            net_risk_paise = None
                    if net_risk_paise is None and stop_val is not None:
                        entry_paise = paise(ref_entry)
                        stop_paise = paise(stop_val)
                        if entry_paise > stop_paise:
                            net_risk_paise = p["quantity"] * (entry_paise - stop_paise) + entry_fee_paise
                    r_mult = (
                        compute_r_multiple(unrl - entry_fee_paise, net_risk_paise)
                        if (unrl is not None and net_risk_paise is not None)
                        else None
                    )
                    rr_info = {
                        "stop_distance_pct": stop_dist_pct,
                        "target_distance_pct": target_dist_pct,
                        "rr_ratio": rr_ratio,
                        "r_multiple_current": r_mult,
                        "r_multiple_gross": r_mult_gross,
                    }
                q_item = quotes.get(symbol) if isinstance(quotes, dict) else None
                pm_item = pos_marks.get(symbol) if isinstance(pos_marks, dict) else None
                day_chg = q_item.get("change_pct") if isinstance(q_item, dict) and q_item.get("change_pct") is not None else (
                    pm_item.get("change_pct") if isinstance(pm_item, dict) else None
                )
                rows.append({"symbol": symbol, "exchange": "BSE" if symbol.startswith("BSE:") else "NSE",
                             "quantity": p["quantity"], "average_price": p["average_price"], "cost_paise": cost_p,
                             "mark": p["mark"],
                             "mark_source": p.get("mark_source"),
                             "mark_timestamp": p.get("mark_timestamp"),
                             "mark_fetched_at": p.get("mark_fetched_at"),
                             "mark_freshness_s": p.get("mark_freshness_s"),
                             "mark_fallback": p.get("mark_fallback", False),
                             "mark_reject_reason": p.get("mark_reject_reason"),
                             "day_change_pct": day_chg, "unrealized_paise": unrl,
                             "opened_at": first, "origin": terms["origin"] if terms else None,
                             "stop": stop_val, "target": target_val, "risk_reward": rr_info,
                             "thesis": plan["reason"] if plan and plan["reason"] else None,
                             "decision": dict(decision) if decision else None,
                             "sector": sectors.get(catalog.get(symbol)) or labels.get(symbol)})
            equity_paise = paise(account["equity"]) if account["equity"] is not None else None
            for r in rows:
                r["allocation_pct"] = (round(100 * r["quantity"] * r["mark"] / account["equity"], 2)
                                       if r["mark"] is not None and account["equity"] else None)
            day_info = daily_loss.daily_pnl(conn, "paper", today, marks)
            pending = paper_execution.list_paper_orders(conn, states=("PENDING", "PARTIALLY_FILLED"), limit=50)
            today_rows = [
                {**dict(o), "charges": json.loads(o["charges"]) if o["charges"] else {"legacy": o["fee_paise"]},
                 "category": "SIMULATED_FILL"}
                for o in conn.execute(
                    """SELECT o.id,o.symbol,o.side,o.quantity,o.price,o.fee,o.fee_paise,o.realized_paise,o.status,
                              o.created_at,c.charges,c.product
                       FROM orders o LEFT JOIN paper_fill_costs c ON c.order_id=o.id
                       WHERE o.status='FILLED' AND o.trading_day=? ORDER BY o.id DESC LIMIT 50""",
                    (today,),
                )
            ]
            rejected = []
            for r in paper_execution.list_paper_orders(conn, states=("REJECTED",), limit=20):
                rejected.append({"id": r["id"], "symbol": r["symbol"], "side": r["side"], "order_type": r["order_type"],
                                 "quantity": r["quantity"], "reason": r["reason"], "at": r["updated_at"],
                                 "category": "PAPER_ORDER"})
            try:
                for r in conn.execute(
                    """SELECT i.id,i.symbol,i.side,i.quantity,i.created,j.reason
                       FROM execution_intents i JOIN paper_order_rejections j ON j.intent_id=i.id
                       WHERE i.state='REJECTED' ORDER BY i.created DESC LIMIT 20"""
                ):
                    rejected.append({"id": r["id"], "symbol": r["symbol"], "side": r["side"], "order_type": "MARKET",
                                     "quantity": r["quantity"], "reason": r["reason"], "at": r["created"],
                                     "category": "PAPER_ORDER"})
            except sqlite3.OperationalError:
                pass
            rejected.sort(key=lambda x: x.get("at") or 0, reverse=True)
            rec = reconcile(conn)
        unrl_out = unrealized_total if all_marked else (0 if not rows else None)
        net_pnl = (account["realized_net_paise"] + unrl_out) if unrl_out is not None else None
        start_cap = STARTING_CAPITAL * 100
        overall_ret = round(100 * net_pnl / start_cap, 2) if net_pnl is not None and start_cap else None
        closed_today = [t for t in today_rows if t.get("side") == "SELL"]
        wins_today = sum(1 for t in closed_today if (t.get("realized_paise") or 0) > 0)
        losses_today = sum(1 for t in closed_today if (t.get("realized_paise") or 0) < 0)
        win_rate = round(100 * wins_today / len(closed_today), 1) if closed_today else None
        gross_exp_paise = paise(account["market_value"]) if account["market_value"] is not None else None
        eq_paise = paise(account["equity"]) if account["equity"] is not None else None
        exp_pct = round(100 * gross_exp_paise / eq_paise, 1) if gross_exp_paise is not None and eq_paise and eq_paise > 0 else None
        cap_pool = account["available_cash_paise"] + total_cost_paise + account["reserved_cash_paise"]
        cap_util_pct = round(100 * (total_cost_paise + account["reserved_cash_paise"]) / cap_pool, 1) if cap_pool > 0 else 0.0
        trade_stats = {
            "closed_today": len(closed_today),
            "wins_today": wins_today,
            "losses_today": losses_today,
            "win_rate_pct": win_rate,
            "gross_exposure_paise": gross_exp_paise,
            "exposure_pct": exp_pct,
            "capital_utilization_pct": cap_util_pct,
        }
        return {
            "positions": rows,
            "cash": account["cash"],
            "reserved_cash_paise": account["reserved_cash_paise"],
            "available_cash_paise": account["available_cash_paise"],
            "invested_paise": total_cost_paise,
            "market_value": account["market_value"],
            "equity": account["equity"],
            "realized_net_paise": account["realized_net_paise"],
            "unrealized_paise": unrl_out,
            "net_pnl_paise": net_pnl,
            "daily_pnl_paise": day_info["total"],
            "total_fees_paise": account["total_fees_paise"],
            "overall_return_pct": overall_ret,
            "starting_capital_paise": start_cap,
            "emergency_stop": account["emergency_stop"],
            "real_broker_order_available": False,
            "data_status": {
                "connection": conn_state,
                "token_status": token_status,
                "market_data": ms.get("market_data"),
                "quote_overall": q_overall,
                "last_quote_at": last_quote_at,
                "segments": segments,
                "data_mode": data_mode,
            },
            "pending_orders": pending,
            "today_trades": today_rows,
            "rejected_orders": rejected[:25],
            "trade_stats": trade_stats,
            "reconciliation": {"unresolved": rec["unresolved"], "cash_paise": rec["cash_paise"],
                               "reserved_cash_paise": rec["reserved_cash_paise"]},
        }

    @router.get("/reconcile")
    def reconciliation(request: Request):
        localhost_settings(request)
        store = current_store()
        with store.connect() as conn:
            return {"ledger": reconcile(conn), "audit_chain": verify_audit_chain(conn, store.checkpoint_dir)}

    return router
