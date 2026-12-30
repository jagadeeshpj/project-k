"""Two-phase intraday paper rotation backed by confirmed fills in the existing ledger."""

from datetime import datetime, timedelta
from decimal import Decimal, ROUND_FLOOR
import json
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from backend import daily_loss, strategy_book
from backend.cash_equity_costs import Charges, adverse_price, affordable_shares, paper_charges, stored_terms
from backend.intelligence import canonical_symbol, held as compliance_hold
from backend.lifecycle import (IST, PAPER_STRATEGY_VERSION, UNIVERSE_SYMBOL, active, day_key, entry_cutoff, guard_order_window,
                               paise, reconcile)
from backend.market_intelligence import collect, validate_candidate
from backend.upstox import MarketError, load_settings
from backend.upstox_routes import localhost_settings


SCHEMA = """
CREATE TABLE IF NOT EXISTS paper_rotations (
    id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES trading_sessions(id),
    source_symbol TEXT NOT NULL, replacement_symbol TEXT NOT NULL, strategy TEXT NOT NULL,
    capital_sleeve TEXT NOT NULL CHECK(capital_sleeve='intraday'), session_settings TEXT NOT NULL,
    position_version TEXT NOT NULL, quantity INTEGER NOT NULL CHECK(quantity>0),
    status TEXT NOT NULL CHECK(status IN ('EXIT_RESERVED','PROCEEDS_RESERVED','COMPLETED','CANCELLED')),
    version INTEGER NOT NULL, created INTEGER NOT NULL, updated INTEGER NOT NULL, expires INTEGER NOT NULL,
    exit_request TEXT NOT NULL UNIQUE, entry_request TEXT NOT NULL UNIQUE,
    exit_order INTEGER UNIQUE REFERENCES orders(id), entry_order INTEGER UNIQUE REFERENCES orders(id),
    candidate TEXT REFERENCES opportunity_records(id), proceeds INTEGER NOT NULL DEFAULT 0 CHECK(proceeds>=0),
    reserved_paise INTEGER NOT NULL DEFAULT 0 CHECK(reserved_paise>=0 AND reserved_paise<=proceeds),
    comparison TEXT, reason TEXT,
    CHECK(source_symbol<>replacement_symbol),
    CHECK(status='PROCEEDS_RESERVED' OR reserved_paise=0),
    CHECK((status<>'COMPLETED') OR (exit_order IS NOT NULL AND entry_order IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS rotation_reserved_position ON paper_rotations(source_symbol) WHERE status='EXIT_RESERVED';
CREATE UNIQUE INDEX IF NOT EXISTS rotation_reserved_target ON paper_rotations(replacement_symbol)
    WHERE status IN ('EXIT_RESERVED','PROCEEDS_RESERVED');
CREATE INDEX IF NOT EXISTS rotation_session_state ON paper_rotations(session_id,status,expires);
"""
OPEN = ("EXIT_RESERVED", "PROCEEDS_RESERVED")
HORIZON_MINUTES = 30
MIN_SAMPLES = 20
HYSTERESIS_BPS = 50
SLIPPAGE_BPS = 5
IMPACT_BPS = 5


class RotationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    id: UUID
    session_id: UUID
    source_symbol: str = Field(max_length=54)
    replacement_symbol: str = Field(max_length=54)
    quantity: int = Field(ge=1, le=10000)


class CancelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(ge=1)


def cash_reserved(conn, except_id=None):
    return conn.execute("""SELECT COALESCE(SUM(reserved_paise),0) FROM paper_rotations
                           WHERE status='PROCEEDS_RESERVED' AND id IS NOT ?""", (except_id,)).fetchone()[0]


def ledger_issues(conn, cash, reserved):
    stale = conn.execute("""SELECT COUNT(*) FROM paper_rotations r
        WHERE (r.status='EXIT_RESERVED' AND r.quantity>COALESCE(
                (SELECT p.quantity FROM positions p WHERE p.symbol=r.source_symbol),0))
        OR (r.status='PROCEEDS_RESERVED' AND NOT EXISTS (
            SELECT 1 FROM orders o JOIN execution_intents i ON i.order_id=o.id
            WHERE o.id=r.exit_order AND i.id=r.exit_request AND o.status='FILLED' AND i.state='FILLED'
            AND o.symbol=r.source_symbol AND o.side='SELL' AND o.quantity=r.quantity
            AND o.price_paise*o.quantity-o.fee_paise=r.proceeds))""").fetchone()[0]
    return int(reserved > cash) + stale


def update(store, conn, row, destination, now, *, reason=None, exit_order=None, entry_order=None,
           candidate=None, proceeds=None, reserved=0, comparison=None):
    transitions = {"EXIT_RESERVED": {"PROCEEDS_RESERVED", "CANCELLED"},
                   "PROCEEDS_RESERVED": {"COMPLETED", "CANCELLED"}}
    if destination not in transitions.get(row["status"], ()):
        raise ValueError("Rotation transition is unavailable")
    result = conn.execute("""UPDATE paper_rotations SET status=?,version=version+1,updated=?,reason=?,
        exit_order=COALESCE(?,exit_order),entry_order=COALESCE(?,entry_order),candidate=COALESCE(?,candidate),
        proceeds=COALESCE(?,proceeds),reserved_paise=?,comparison=COALESCE(?,comparison)
        WHERE id=? AND version=? AND status=? RETURNING *""",
        (destination, now, reason, exit_order, entry_order, candidate, proceeds, reserved,
         json.dumps(comparison) if comparison else None, row["id"], row["version"], row["status"])).fetchone()
    if not result:
        raise ValueError("Rotation changed concurrently")
    store.audit("paper_rotation_transition", {"rotation": row["id"], "state": destination, "reason": reason,
                                             "version": result["version"]}, conn)
    return result


def cancel_pending(store, conn, now, reason, *, session_id=None, symbol=None, expired=False):
    rows = conn.execute("""SELECT * FROM paper_rotations WHERE status IN ('EXIT_RESERVED','PROCEEDS_RESERVED')
        AND (? IS NULL OR session_id=?) AND (? IS NULL OR source_symbol=? OR replacement_symbol=?)
        AND (?=0 OR expires<=?)""", (session_id, session_id, symbol, symbol, symbol, int(expired), now)).fetchall()
    for row in rows:
        update(store, conn, row, "CANCELLED", now, reason=reason)


def guard_book(store, conn, symbol, side, quantity, total, now, *, protective=False, rotation=None,
               exempt_pending_id: str | None = None):
    if protective:
        cancel_pending(store, conn, now, "Superseded by protective execution", symbol=symbol)
        return
    from backend.paper_execution import pending_reserved_paise, pending_sell_reserved_qty

    exempt = rotation["id"] if rotation else None
    if side == "BUY":
        if conn.execute("""SELECT 1 FROM paper_rotations WHERE (source_symbol=? OR replacement_symbol=?) AND id IS NOT ?
                           AND status IN ('EXIT_RESERVED','PROCEEDS_RESERVED')""", (symbol, symbol, exempt)).fetchone():
            raise ValueError("This instrument participates in an active paper rotation")
        cash = paise(conn.execute("SELECT value FROM settings WHERE key='cash'").fetchone()[0])
        if total > cash - cash_reserved(conn, exempt) - pending_reserved_paise(conn, except_id=exempt_pending_id):
            raise ValueError("Paper cash is reserved for an authorized rotation or pending BUY order")
        if rotation:  # the rotation's capital sleeve is its strategy horizon; its own reservation is exempt
            strategy_book.guard(conn, rotation["capital_sleeve"], total, except_rotation=exempt)
    elif side == "SELL":
        held = conn.execute("SELECT quantity FROM positions WHERE symbol=?", (symbol,)).fetchone()
        reserved = conn.execute("""SELECT COALESCE(SUM(quantity),0) FROM paper_rotations
            WHERE source_symbol=? AND status='EXIT_RESERVED' AND id IS NOT ?""", (symbol, exempt)).fetchone()[0]
        reserved += pending_sell_reserved_qty(conn, symbol, except_id=exempt_pending_id)
        if held and quantity > held[0] - reserved:
            raise ValueError("Shares are reserved for an authorized paper rotation or pending SELL order")


def authorized(conn, rotation, now):
    session = active(conn)
    config = guard_order_window(session, rotation["session_id"], rotation["source_symbol"], now)
    guard_order_window(session, rotation["session_id"], rotation["replacement_symbol"], now)
    if (config.end_policy != "close_intraday" or not config.manual_sell or not config.manual_buy
            or rotation["strategy"] != config.strategy or rotation["session_settings"] != session["settings"]
            or now >= rotation["expires"]):
        raise ValueError("The rotation permissions or deadline changed")
    blocked = conn.execute("""SELECT 1 FROM settings WHERE key IN ('emergency_stop','shutdown_prepared')
                              AND value='true' LIMIT 1""").fetchone()
    if blocked:
        raise ValueError("Paper rotations are paused")
    if entry_cutoff(session) - now < HORIZON_MINUTES * 60:
        raise ValueError("The authorized window has less than 30 minutes remaining")
    return session, config


def position(conn, symbol):
    return conn.execute("""SELECT p.quantity,p.updated_at,p.cost_paise,t.session_id,t.origin,t.strategy,t.terms,
                         m.stop,m.target FROM positions p JOIN paper_position_terms t USING(symbol)
                         JOIN managed_positions m USING(symbol) WHERE p.symbol=?""", (symbol,)).fetchone()


def fingerprint(held):
    return json.dumps(dict(held), sort_keys=True)


def reserve(store, body):
    from sqlite3 import IntegrityError

    identifier, session_id = str(body.id), str(body.session_id)
    source, replacement = body.source_symbol.upper(), body.replacement_symbol.upper()
    if source == replacement or not all(UNIVERSE_SYMBOL.fullmatch(value) for value in (source, replacement)):
        raise ValueError("Choose two distinct venue-qualified cash-equity instruments")
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        prior = conn.execute("SELECT * FROM paper_rotations WHERE id=?", (identifier,)).fetchone()
        if prior:
            if tuple(prior[key] for key in ("session_id", "source_symbol", "replacement_symbol", "quantity")) != (
                    session_id, source, replacement, body.quantity):
                raise ValueError("Rotation request ID already used for different instructions")
            return as_public(prior)
        now = conn.execute("SELECT unixepoch()").fetchone()[0]
        cancel_pending(store, conn, now, "Authorization expired", expired=True)
        session = active(conn)
        config = guard_order_window(session, session_id, source, now)
        expires = min(now + 15 * 60, entry_cutoff(session) - HORIZON_MINUTES * 60 + 1)
        authorized(conn, {"session_id": session_id, "source_symbol": source, "replacement_symbol": replacement,
                          "strategy": config.strategy, "session_settings": session["settings"], "expires": expires}, now)
        held = position(conn, source)
        if (not held or held["origin"] != "AGENT" or held["session_id"] != session_id or held["strategy"] != config.strategy
                or json.loads(held["terms"])["product"] != "intraday" or held["quantity"] < body.quantity):
            raise ValueError("Choose eligible shares from a managed intraday position opened by this session")
        if conn.execute("SELECT 1 FROM positions WHERE symbol=?", (replacement,)).fetchone():
            raise ValueError("Choose a replacement that has no open paper position")
        strategy_book.guard(conn, "intraday", 0, ignore_symbol=source if held["quantity"] == body.quantity else None)
        if conn.execute("""SELECT 1 FROM paper_rotations WHERE status IN ('EXIT_RESERVED','PROCEEDS_RESERVED')
            AND (source_symbol IN (?,?) OR replacement_symbol IN (?,?))""", (source, replacement, source, replacement)).fetchone():
            raise ValueError("An active rotation already uses one of these instruments")
        try:
            row = conn.execute("""INSERT INTO paper_rotations(id,session_id,source_symbol,replacement_symbol,strategy,
                capital_sleeve,session_settings,position_version,quantity,status,version,created,updated,expires,exit_request,entry_request)
                VALUES(?,?,?,?,?,'intraday',?, ?,?,'EXIT_RESERVED',1,?,?,?,?,?) RETURNING *""",
                (identifier, session_id, source, replacement, config.strategy, session["settings"], fingerprint(held),
                 body.quantity, now, now, expires, str(uuid4()), str(uuid4()))).fetchone()
        except IntegrityError:
            raise ValueError("A conflicting paper rotation already reserves those shares or the replacement") from None
        store.audit("paper_rotation_authorized", {"rotation": identifier, "source": source, "replacement": replacement,
                                                 "quantity": body.quantity}, conn)
        return as_public(row)


def pending(store, session_id):
    with store.connect() as conn:
        return {row["replacement_symbol"]: dict(row) for row in conn.execute("""SELECT * FROM paper_rotations
            WHERE session_id=? AND status='EXIT_RESERVED' AND expires>unixepoch()""", (session_id,))}


def preview_budget(store, market, rotation):
    """Estimate the maximum prospective proceeds for pre-AI screening only."""
    source = rotation["source_symbol"]
    tick = market.quote_snapshot()[0].get(source, {})
    if tick.get("source") != "LIVE" or not tick.get("price"):
        raise ValueError("A fresh mark is needed to screen proposed rotation proceeds")
    with store.connect() as conn:
        held = position(conn, source)
        if not held or fingerprint(held) != rotation["position_version"]:
            raise ValueError("The proposed source position changed")
        gross = adverse_price(paise(tick["price"]), "SELL", spread_bps=50, slippage_bps=SLIPPAGE_BPS,
                              impact_bps=IMPACT_BPS) * rotation["quantity"]
        return max(0, gross - paper_charges(conn, stored_terms(conn, source), day_key(), "SELL", gross).total)


def historical_samples(store, market, rotation, now):
    """Pair one completed regular-session return per date and use the same forward window."""
    config = load_settings(store)
    local = datetime.fromtimestamp(now, IST)
    slot = (local.hour * 60 + local.minute + 4) // 5 * 5
    if not 555 <= slot <= 900:
        raise ValueError("The regular session cannot support this rotation comparison window")
    start, end = local.date() - timedelta(days=45), local.date() - timedelta(days=1)

    def observations(symbol):
        slots = {}
        for bar in market.candles(config, symbol, "5m", start, end, store=store):
            stamp = datetime.fromtimestamp(bar["time"], IST)
            if stamp.weekday() >= 5 or not start <= stamp.date() <= end or stamp.second:
                continue
            minute = stamp.hour * 60 + stamp.minute
            if minute in (slot, slot + HORIZON_MINUTES):
                slots.setdefault(stamp.date(), {})[minute] = Decimal(str(bar["open"]))
        return {day: (values[slot + HORIZON_MINUTES] / values[slot] - 1) * 10000 for day, values in slots.items()
                if slot in values and slot + HORIZON_MINUTES in values}

    source = observations(rotation["source_symbol"])
    target = observations(rotation["replacement_symbol"])
    dates = sorted(source.keys() & target.keys())
    if len(dates) < MIN_SAMPLES:
        raise ValueError(f"Rotation requires {MIN_SAMPLES} comparable completed market dates")
    return {"slot": slot, "from": dates[0].isoformat(), "to": dates[-1].isoformat(),
            "samples": [(source[day], target[day]) for day in dates]}


def live_books(store, market, rotation):
    symbols = (rotation["source_symbol"], rotation["replacement_symbol"])
    config = load_settings(store)
    batch = {symbol: {"instrument_key": market.symbol_key(config, symbol)} for symbol in symbols}
    _, results = collect(market, config, batch, priority=True)
    ticks = market.quote_snapshot()[0]
    for symbol, (book, reason) in results.items():
        tick = ticks.get(symbol, {})
        if reason or not book or tick.get("source") != "LIVE" or tick.get("instrument_key") != batch[symbol]["instrument_key"]:
            raise ValueError(f"{symbol} has no fresh eligible market book")
        if abs(book["price"] / tick["price"] - 1) > .0025:
            raise ValueError("Streaming and order-book prices disagree")
        book["at"] = min(book["trade_time"], tick["trade_time"])
    return ticks, {symbol: results[symbol][0] for symbol in symbols}


def specialists_approved(reports):
    # Import locally because the engine also calls this service.
    from backend.engine import ROLES

    return not (len(reports) != len(ROLES) or {report["agent"] for report in reports} != set(ROLES)
                or any(report["verdict"] != "BUY" or report.get("objections") or not report.get("source") for report in reports))


def approval(conn, identifier, rotation, now, issuer=None):
    row = conn.execute("""SELECT o.*,d.id AS decision_id,d.reports,t.state AS task_state,t.lease_until
        FROM opportunity_records o JOIN research_decisions x ON x.candidate=o.id JOIN decisions d ON d.id=x.decision_id
        JOIN research_tasks t ON t.id=o.id WHERE o.id=? AND d.action='BUY'""", (identifier,)).fetchone()
    if (not row or row["session_id"] != rotation["session_id"] or row["symbol"] != rotation["replacement_symbol"]
            or row["strategy"] != PAPER_STRATEGY_VERSION or row["state"] not in {"APPROVED", "VALIDATED"}
            or row["task_state"] != "running" or (row["lease_until"] or 0) <= now or row["expires"] <= now
            or (row["evidence_at"] or 0) < rotation["created"] or now - row["evidence_at"] > 90):
        raise ValueError("No current approved replacement with a valid research lease")
    if not specialists_approved(json.loads(row["reports"])):
        raise ValueError("All five specialist approvals are required for rotation")
    if conn.execute("""SELECT 1 FROM intel_events e WHERE e.symbol IN (?,?,?,?) AND e.updated_at>? AND e.materiality>=60
        AND EXISTS (SELECT 1 FROM intel_evidence f WHERE f.event_id=e.id AND f.verified=1) LIMIT 1""",
        (rotation["source_symbol"], rotation["replacement_symbol"], canonical_symbol(rotation["source_symbol"]),
         canonical_symbol(rotation["replacement_symbol"]), row["evidence_at"])).fetchone():
        raise ValueError("New verified corporate evidence requires a new rotation review")
    from backend.investor_gate import require_investor_gate
    require_investor_gate(conn, rotation["replacement_symbol"], "BUY", protective=False, autonomous=True, now=now,
                          candidate_id=identifier, issuer=issuer)


def values(conn, rotation, terms, old_terms, config, ticks, books, samples, now, volume):
    from backend.core import PAPER_BUY_CAP

    source, target = rotation["source_symbol"], rotation["replacement_symbol"]
    day = day_key(now)
    old, new = books[source], books[target]
    if any(not -5 <= now - item["at"] <= 45 for item in books.values()):
        raise ValueError("A rotation market observation expired")
    if not old_terms or not terms or old_terms.isin == terms.isin or terms.product != rotation["capital_sleeve"]:
        raise ValueError("Rotation requires a distinct issuer within the same capital sleeve")
    if any(compliance_hold(conn, symbol, contract.isin) for symbol, contract in ((source, old_terms), (target, terms))):
        raise ValueError("A rotation issuer is on compliance hold")
    local = datetime.fromtimestamp(now, IST)
    if (local.hour * 60 + local.minute + 4) // 5 * 5 != samples["slot"]:
        raise ValueError("The matched historical comparison window changed")
    quantity = rotation["quantity"]
    if not rotation["exit_order"] and (old.get("bid_quantity") or 0) < quantity:
        raise ValueError("Insufficient displayed depth to sell the reserved quantity")
    mark = paise(ticks[source]["price"])
    new_mark = paise(ticks[target]["price"])
    sell = adverse_price(paise(old["bid"]), "SELL", slippage_bps=SLIPPAGE_BPS, impact_bps=IMPACT_BPS)
    buy = adverse_price(paise(new["ask"]), "BUY", slippage_bps=SLIPPAGE_BPS, impact_bps=IMPACT_BPS)
    if not paise(old["lower_circuit"]) < sell < paise(old["upper_circuit"]) or not paise(new["lower_circuit"]) < buy < paise(new["upper_circuit"]):
        raise ValueError("A rotation fill price is outside exchange circuit limits")
    exit_value = sell * quantity
    proceeds = rotation["proceeds"] if rotation["exit_order"] else exit_value - paper_charges(conn, old_terms, day, "SELL", exit_value).total
    budget = min(proceeds, PAPER_BUY_CAP * 100)
    if rotation["exit_order"]:
        budget = min(budget, rotation["reserved_paise"])
    units = affordable_shares(budget, buy, lambda gross: paper_charges(conn, terms, day, "BUY", gross),
                              maximum=min(volume // 1000, new.get("ask_quantity") or 0, 10_000))
    stop, target_price = buy * 98 // 100, (buy * 104 + 99) // 100
    sleeve = rotation["capital_sleeve"] if "capital_sleeve" in rotation.keys() else "intraday"
    strat_cfg = strategy_book.load(conn).strategies.get(strategy_book.canonical_horizon(sleeve or "intraday"))
    cash_row = conn.execute("SELECT value FROM settings WHERE key='cash'").fetchone()
    committed_row = conn.execute("SELECT COALESCE(SUM(cost_paise),0) FROM positions").fetchone()
    equity_paise = (paise(cash_row[0]) if cash_row else 0) + int(committed_row[0] or 0)
    if strat_cfg is not None and equity_paise > 0:
        pct_risk = int(equity_paise * (strat_cfg.risk_per_trade_pct / 100.0))
        risk_budget = min(config.max_position_risk_rupees * 100, pct_risk)
    else:
        risk_budget = config.max_position_risk_rupees * 100
    distance = buy - stop

    def stop_fees(loss):
        count = loss // distance
        return Charges(legacy=paper_charges(conn, terms, day, "BUY", count * buy).total
                       + paper_charges(conn, terms, day, "SELL", count * stop).total)

    units = affordable_shares(risk_budget, distance, stop_fees, maximum=units)
    if units < 1:
        raise ValueError("Confirmed eligible proceeds would not cover a share within the replacement risk budget")
    settlement = units * buy + paper_charges(conn, terms, day, "BUY", units * buy).total

    def liquidation(mark_paise, count, observed_move, book, contract):
        projected = int((Decimal(mark_paise) * (1 + observed_move / 10000)).to_integral_value(rounding=ROUND_FLOOR))
        projected = max(1, projected)
        friction = int(Decimal(str(book["spread"])) * 10000 + 1)
        gross = adverse_price(projected, "SELL", spread_bps=friction, slippage_bps=SLIPPAGE_BPS, impact_bps=IMPACT_BPS) * count
        return gross - paper_charges(conn, contract, day, "SELL", gross).total

    margins = []
    for old_return, new_return in samples["samples"]:
        keep = liquidation(mark, quantity, old_return, old, old_terms)
        replace = proceeds - settlement + liquidation(new_mark, units, new_return, new, terms)
        margins.append(replace - max(keep, proceeds))
    # Use the lower quartile of paired outcomes. This is a historical sensitivity statistic.
    margin = sorted(margins)[(len(margins) - 1) // 4]
    buffer = (mark * quantity * HYSTERESIS_BPS + 9999) // 10000
    if margin <= buffer:
        raise ValueError("Paired historical outcomes did not clear the cost and hysteresis gate")
    return {"exit_paise": sell, "entry_paise": buy, "stop_paise": stop, "target_paise": target_price,
            "quantity": units, "modeled_settlement_paise": settlement, "modeled_proceeds_paise": proceeds,
            "worst_quartile_advantage_paise": margin, "buffer_paise": buffer, "samples": len(margins),
            "historical_from": samples["from"], "historical_to": samples["to"], "comparison_minutes": HORIZON_MINUTES}


def reviewed_books(store, market, rotation, candidate, evidence):
    ticks, books = live_books(store, market, rotation)
    reason = validate_candidate(market, store, candidate, evidence, ticks.get(rotation["replacement_symbol"]))
    if reason:
        raise ValueError(reason)
    refreshed = market.quote_snapshot()[0]
    for symbol, tick in ticks.items():
        if symbol not in books:
            continue
        fresh = refreshed.get(symbol, {})
        if fresh.get("source") != "LIVE" or paise(fresh["price"]) != paise(tick["price"]):
            raise ValueError("A streaming price changed during independent rotation validation")
    instrument = market.fee_instrument(rotation["replacement_symbol"], ticks[rotation["replacement_symbol"]])
    return ticks, books, instrument


@daily_loss.persist_breach
def run_rotation(store, market, rotation, identifier, candidate, evidence, volume):
    from backend.core import PAPER_BUY_CAP, commit_paper_fill, paper_order_terms

    samples = historical_samples(store, market, rotation, int(datetime.now(IST).timestamp()))
    exit_terms = None
    for phase in ("EXIT_RESERVED", "PROCEEDS_RESERVED"):
        ticks, books, instrument = reviewed_books(store, market, rotation, candidate, evidence)
        source, target = rotation["source_symbol"], rotation["replacement_symbol"]
        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            now = conn.execute("SELECT unixepoch()").fetchone()[0]
            current = conn.execute("SELECT * FROM paper_rotations WHERE id=?", (rotation["id"],)).fetchone()
            if (not current or current["version"] != rotation["version"] or current["status"] != phase
                    or current["candidate"] not in (None, identifier)):
                raise ValueError("Rotation changed before execution")
            session, config = authorized(conn, current, now)
            approval(conn, identifier, current, now, issuer=getattr(instrument, "isin", None))
            if reconcile(conn)["unresolved"]:
                raise ValueError("The paper ledger needs reconciliation")
            if conn.execute("SELECT 1 FROM positions WHERE symbol=?", (target,)).fetchone():
                raise ValueError("The replacement position is already open")
            terms = paper_order_terms(conn, target, instrument, managed=True, session=session)
            if phase == "EXIT_RESERVED":
                held = position(conn, source)
                if (not held or fingerprint(held) != current["position_version"] or held["quantity"] < current["quantity"]
                        or not held["stop"] < ticks[source]["price"] < held["target"]):
                    raise ValueError("Position changed or protective execution takes priority")
                exit_terms = stored_terms(conn, source)
            else:
                remaining = position(conn, source)
                if remaining and not remaining["stop"] < ticks[source]["price"] < remaining["target"]:
                    raise ValueError("Protective execution takes priority for the remaining shares")
            comparison = values(conn, current, terms, exit_terms, config, ticks, books, samples, now, volume)
            strategy_book.guard(conn, current["capital_sleeve"], comparison["modeled_settlement_paise"], except_rotation=current["id"],
                                risk_paise=comparison["quantity"] * (comparison["entry_paise"] - comparison["stop_paise"]),
                                ignore_symbol=source if phase == "EXIT_RESERVED" and held["quantity"] == current["quantity"] else None)
            if phase == "EXIT_RESERVED":
                marks = {symbol: paise(tick["price"]) for symbol, tick in ticks.items()} | {source: comparison["exit_paise"]}
                exit_charges = max(0, current["quantity"] * comparison["exit_paise"] - comparison["modeled_proceeds_paise"])
                verdict = daily_loss.check_buy(conn, "paper", now, marks=marks, pending_charges=exit_charges)
                if not verdict["ok"]:  # never sell for a replacement the daily loss limit would refuse
                    raise daily_loss.DailyLossBlocked(verdict)
                exposure = conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0] - int(held["quantity"] == current["quantity"])
                if exposure >= 3:
                    raise ValueError("The projected exit would leave no independent risk capacity for the replacement")
                fill = commit_paper_fill(store, conn, source, "SELL", current["quantity"], comparison["exit_paise"],
                                         current["exit_request"], quote_observed_at=books[source]["at"], rotation=current)
                gross, fee = conn.execute("SELECT price_paise*quantity,fee_paise FROM orders WHERE id=?", (fill["id"],)).fetchone()
                proceeds = gross - fee
                committed = conn.execute("SELECT COALESCE(SUM(cost_paise),0) FROM positions").fetchone()[0]
                session_room = (proceeds if config.capital_rupees is None
                                else config.capital_rupees * 100 - committed - cash_reserved(conn))
                reserve_paise = max(0, min(proceeds, PAPER_BUY_CAP * 100,
                                           session_room,
                                           strategy_book.capital_room(conn, current["capital_sleeve"])))
                rotation = dict(update(store, conn, current, "PROCEEDS_RESERVED", now, exit_order=fill["id"],
                                       candidate=identifier, proceeds=proceeds, reserved=reserve_paise, comparison=comparison))
                if reconcile(conn)["unresolved"]:
                    raise ValueError("The sale and reservation failed reconciliation")
                continue
            confirmed = conn.execute("""SELECT 1 FROM orders o JOIN execution_intents i ON i.order_id=o.id
                WHERE o.id=? AND i.id=? AND o.status='FILLED' AND i.state='FILLED' AND o.price_paise*o.quantity-o.fee_paise=?""",
                (current["exit_order"], current["exit_request"], current["proceeds"])).fetchone()
            if not confirmed or comparison["modeled_settlement_paise"] > current["reserved_paise"]:
                raise ValueError("Replacement settlement exceeds confirmed eligible proceeds")
            approved_price = paise(ticks[target]["price"])
            conn.execute("""UPDATE opportunity_records SET state='VALIDATED',execution_check_at=?,execution_price_paise=?
                            WHERE id=?""", (now, approved_price, identifier))
            fill = commit_paper_fill(store, conn, target, "BUY", comparison["quantity"], comparison["entry_paise"],
                                     current["entry_request"], managed=(comparison["stop_paise"] / 100, comparison["target_paise"] / 100),
                                     issuer=instrument.isin, session_id=current["session_id"], instrument=instrument, sizing_volume=volume,
                                     quote_observed_at=books[target]["at"], rotation=current, approved_quote_paise=approved_price)
            conn.execute("INSERT INTO paper_position_strategy VALUES (?,?,?)", (target, current["capital_sleeve"], now))
            update(store, conn, current, "COMPLETED", now, entry_order=fill["id"], comparison=comparison)
            if reconcile(conn)["unresolved"]:
                raise ValueError("The completed rotation failed reconciliation")
            return fill


def abort(store, identifier, reason, candidate):
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM paper_rotations WHERE id=?", (identifier,)).fetchone()
        if row and row["status"] in OPEN and row["candidate"] in (None, candidate):
            now = conn.execute("SELECT unixepoch()").fetchone()[0]
            update(store, conn, row, "CANCELLED", now, reason=reason)


def as_public(row):
    keys = ("id", "session_id", "source_symbol", "replacement_symbol", "quantity", "status", "version",
            "created", "updated", "expires", "exit_order", "entry_order", "proceeds", "reserved_paise", "reason")
    return {**{key: row[key] for key in keys}, "comparison": json.loads(row["comparison"]) if row["comparison"] else None}


def rotation_router(current_store, market, fixture_mode):
    router = APIRouter(prefix="/api/portfolio/rotations")

    @router.get("")
    def report(request: Request):
        localhost_settings(request)
        with current_store().connect() as conn:
            session = active(conn)
            now = conn.execute("SELECT unixepoch()").fetchone()[0]
            eligible = []
            session_id = None
            if session and not fixture_mode():
                try:
                    config = guard_order_window(session, session["id"], None, now)
                except ValueError:
                    pass
                else:
                    if (config.end_policy == "close_intraday" and config.manual_buy and config.manual_sell
                            and entry_cutoff(session) - now >= HORIZON_MINUTES * 60):
                        session_id = session["id"]
                        eligible = [dict(row) for row in conn.execute("""SELECT p.symbol,p.quantity FROM positions p
                            JOIN paper_position_terms t USING(symbol) JOIN managed_positions m USING(symbol)
                            WHERE t.session_id=? AND t.origin='AGENT' AND t.strategy=? AND t.terms->>'product'='intraday'
                            ORDER BY p.symbol""", (session_id, config.strategy))]
            return {"rotations": [as_public(row) for row in conn.execute(
                "SELECT * FROM paper_rotations ORDER BY created DESC,rowid DESC LIMIT 30")],
                    "session_id": session_id, "eligible_positions": eligible}

    @router.post("", status_code=201)
    def authorize(body: RotationRequest, request: Request):
        localhost_settings(request)
        if fixture_mode():
            raise HTTPException(409, "Rotation requires an authorized real-data paper session")
        store = current_store()
        try:
            symbol = body.replacement_symbol.upper()
            if not UNIVERSE_SYMBOL.fullmatch(symbol):
                raise ValueError("Use a valid NSE or BSE replacement symbol")
            key = market.symbol_key(load_settings(store), symbol)
            with market.lock:
                listed = market.catalog.get(symbol, {})
                if listed.get("instrument_key") != key or not listed.get("autonomous_eligible"):
                    raise ValueError("The replacement requires an eligible cash-equity listing")
            return reserve(store, body)
        except MarketError as error:
            raise HTTPException(error.status, str(error)) from None
        except ValueError as error:
            raise HTTPException(409, str(error)) from None

    @router.post("/{identifier}/cancel")
    def cancel(identifier: UUID, body: CancelRequest, request: Request):
        localhost_settings(request)
        store = current_store()
        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM paper_rotations WHERE id=?", (str(identifier),)).fetchone()
            if not row:
                raise HTTPException(404, "Rotation not found")
            if row["status"] == "CANCELLED" and row["version"] == body.version + 1:
                return as_public(row)
            if row["status"] not in OPEN or row["version"] != body.version:
                raise HTTPException(409, "The rotation state changed. Refresh its current status.")
            now = conn.execute("SELECT unixepoch()").fetchone()[0]
            return as_public(update(store, conn, row, "CANCELLED", now, reason="Cancelled by the operator"))

    return router
