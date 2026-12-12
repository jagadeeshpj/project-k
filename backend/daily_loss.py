"""One daily loss limit for the paper and the real ledger. Day boundary: the IST calendar day. Money: integer paise.

Daily P&L = realized + unrealized - today's charges, where each share is measured exactly once from its day basis:
shares held overnight from the previous trading day's close, shares bought today from their fill price (their buy
charges are in today's charges). Sells consume overnight shares first. A breach is stored per ledger and IST date in
`settings`, so new buys stay blocked for the rest of that IST day even after P&L recovers or the app restarts.
"""
from datetime import UTC, date, datetime, timedelta
from functools import wraps
import json

from backend.lifecycle import IST, SessionSettings, active, day_key, paise, round_div, settings_of

LEDGERS = ("paper", "real")
PREV_CLOSE_LOOKBACK_DAYS = 5  # weekend + holiday; an older bar is not "the previous trading day"
mark_source = None  # set by use_market(): symbols -> {symbol: paise} of fresh LIVE quotes


def use_market(market):
    global mark_source

    def live(symbols):
        quotes, _ = market.quote_snapshot(list(symbols))
        return {s: paise(q["price"]) for s, q in quotes.items() if q.get("source") == "LIVE"}
    mark_source = live


class DailyLossBlocked(ValueError):
    def __init__(self, verdict):
        super().__init__(verdict["reason"])
        self.verdict = verdict


def ist_day(ts) -> str:
    """IST date of an epoch second, an aware datetime or an ISO string (naive values are UTC, like SQLite's)."""
    if isinstance(ts, str):
        ts = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    if isinstance(ts, datetime):
        return (ts if ts.tzinfo else ts.replace(tzinfo=UTC)).astimezone(IST).date().isoformat()
    return day_key(ts)


def _close_before(conn, keys, day):
    oldest = (date.fromisoformat(day) - timedelta(days=PREV_CLOSE_LOOKBACK_DAYS)).isoformat()
    for key in keys:
        row = conn.execute("""SELECT close FROM candle_cache_bars WHERE instrument_key=? AND interval='1d'
                              AND trade_date<? AND trade_date>=? ORDER BY trade_date DESC LIMIT 1""", (key, day, oldest)).fetchone()
        if row:
            return paise(row["close"])
    return None


def _paper(conn, day):
    fills = [dict(r) for r in conn.execute("""SELECT symbol,side,quantity,price_paise,fee_paise,realized_paise FROM orders
                                             WHERE trading_day=? AND status='FILLED' ORDER BY id""", (day,))]
    rows = conn.execute("SELECT symbol,quantity,cost_paise FROM positions WHERE quantity>0").fetchall()
    held = {r["symbol"]: r["quantity"] for r in rows}
    entry, done = {}, set()
    for i, f in enumerate(fills):
        # the first sell today recorded realized = gross - average basis at that moment - charge. If buys came first that
        # average is blended: back out the buys before it to recover the overnight average.
        if f["side"] != "SELL" or f["symbol"] in done:
            continue
        sym = f["symbol"]
        done.add(sym)
        mine = [g for g in fills if g["symbol"] == sym]
        overnight = (held.get(sym, 0) - sum(g["quantity"] for g in mine if g["side"] == "BUY")
                     + sum(g["quantity"] for g in mine if g["side"] == "SELL"))
        if overnight <= 0:
            continue  # no overnight shares: nothing to measure from an overnight basis
        before = [g for g in fills[:i] if g["symbol"] == sym and g["side"] == "BUY"]
        bq, bv = sum(g["quantity"] for g in before), sum(g["quantity"] * g["price_paise"] for g in before)
        basis_total = f["quantity"] * f["price_paise"] - f["fee_paise"] - f["realized_paise"]  # sold qty x avg at sell
        entry[sym] = round_div(basis_total * (overnight + bq) - bv * f["quantity"], f["quantity"] * overnight)
    for r in rows:  # otherwise strip today's buys out of the average cost
        if r["symbol"] not in entry:
            bought = [f for f in fills if f["symbol"] == r["symbol"] and f["side"] == "BUY"]
            quantity = r["quantity"] - sum(f["quantity"] for f in bought)
            if quantity > 0:
                entry[r["symbol"]] = round_div(r["cost_paise"] - sum(f["quantity"] * f["price_paise"] for f in bought), quantity)
    keys = {}
    for r in conn.execute("SELECT symbol,terms FROM paper_position_terms"):
        terms = json.loads(r["terms"])
        keys[r["symbol"]] = [f"{terms.get('exchange')}_EQ|{terms.get('isin')}"]
    return fills, held, entry, keys


def _real(conn, day):
    from backend import real_ledger

    fills = [f for f in real_ledger.fills(conn) if ist_day(f["filled_at"]) == day]
    positions = real_ledger.positions(conn)
    return (fills, {s: p["quantity"] for s, p in positions.items()},
            {s: p["average_price_paise"] for s, p in positions.items()}, real_ledger.instrument_keys(conn))


def _load(conn, ledger, day):
    if ledger not in LEDGERS:
        raise ValueError("Unknown ledger")
    return (_paper if ledger == "paper" else _real)(conn, day)


def marks_for_holdings(conn, ledger, now) -> tuple[dict[str, int], list[str]]:
    """Latest mark per held symbol: a fresh LIVE quote from the app's market feed, else today's cached candle close.
    Returns (marks, missing); nothing older than today is ever used as a mark."""
    day = ist_day(now)
    _, held, _, keys = _load(conn, ledger, day)
    symbols = sorted(held)
    marks = {s: m for s, m in (mark_source(symbols) if mark_source and symbols else {}).items() if s in held}
    for symbol in symbols:
        for key in keys.get(symbol, []) + [symbol]:
            if symbol in marks:
                break
            row = conn.execute("SELECT close FROM candle_cache_bars WHERE instrument_key=? AND trade_date=? ORDER BY time DESC LIMIT 1",
                               (key, day)).fetchone()
            if row:
                marks[symbol] = paise(row["close"])
    return marks, [s for s in symbols if s not in marks]


def daily_pnl(conn, ledger, now, marks=None, prev_closes=None) -> dict:
    """marks / prev_closes: {symbol: paise}. A missing prev close falls back to entry price (flagged); a holding without
    a mark is flagged mark_unavailable and contributes no unrealized move (check_buy fails closed on it)."""
    day = ist_day(now)
    fills, held, entry, keys = _load(conn, ledger, day)
    marks, prev_closes = dict(marks or {}), prev_closes or {}
    parts = []
    for symbol in sorted(set(held) | {f["symbol"] for f in fills}):
        mine = [f for f in fills if f["symbol"] == symbol]
        p = {"symbol": symbol, "quantity": held.get(symbol, 0), "flags": [], "basis_paise": None, "basis_source": None,
             "bought": sum(f["quantity"] for f in mine if f["side"] == "BUY"),
             "buy_gross": sum(f["quantity"] * f["price_paise"] for f in mine if f["side"] == "BUY"),
             "sold": sum(f["quantity"] for f in mine if f["side"] == "SELL"),
             "sell_gross": sum(f["quantity"] * f["price_paise"] for f in mine if f["side"] == "SELL"),
             "fee": sum(f["fee_paise"] for f in mine)}
        p["overnight"] = max(0, p["quantity"] - p["bought"] + p["sold"])
        if p["overnight"]:
            basis, source = prev_closes.get(symbol), "prev_close"
            if basis is None:
                basis = _close_before(conn, keys.get(symbol, []) + [symbol], day)
            if basis is None:
                basis, source = entry.get(symbol), "entry_fallback"
                p["flags"].append("prev_close_unavailable")
            if basis is None:  # nothing honest to measure against: treat those shares as flat
                basis, source = (round_div(p["sell_gross"], p["sold"]) if p["sold"] else marks.get(symbol, 0)), "unavailable"
                p["flags"].append("basis_unavailable")
            p["basis_paise"], p["basis_source"] = basis, source
        p["overnight_sold"] = min(p["overnight"], p["sold"])
        intraday_sold = p["sold"] - p["overnight_sold"]
        p["intraday_cost_sold"] = round_div(p["buy_gross"] * intraday_sold, p["bought"]) if p["bought"] else 0
        p["remaining_intraday"] = p["bought"] - intraday_sold
        parts.append(p)
    realized = unrealized = charges = 0
    components = []
    for p in parts:
        basis, mark = p["basis_paise"] or 0, marks.get(p["symbol"])
        part_realized = p["sell_gross"] - p["overnight_sold"] * basis - p["intraday_cost_sold"]
        if mark is None and p["quantity"]:
            p["flags"].append("mark_unavailable")
        part_unrealized = 0 if mark is None else ((p["overnight"] - p["overnight_sold"]) * (mark - basis)
                                                  + p["remaining_intraday"] * mark - (p["buy_gross"] - p["intraday_cost_sold"]))
        realized, unrealized, charges = realized + part_realized, unrealized + part_unrealized, charges + p["fee"]
        components.append({"symbol": p["symbol"], "overnight_quantity": p["overnight"], "quantity": p["quantity"],
                           "bought_today": p["bought"], "sold_today": p["sold"], "basis_paise": p["basis_paise"],
                           "basis_source": p["basis_source"], "mark_paise": mark, "realized_paise": part_realized,
                           "unrealized_paise": part_unrealized, "charges_paise": p["fee"], "flags": p["flags"],
                           "day_basis_value_paise": (p["overnight"] - p["overnight_sold"]) * basis + p["buy_gross"] - p["intraday_cost_sold"]})
    return {"ledger": ledger, "day": day, "realized": realized, "unrealized": unrealized, "charges": charges,
            "total": realized + unrealized - charges, "components": components}


def limit_paise(conn, ledger) -> int:
    if ledger == "real":
        from backend import real_risk
        return real_risk.load(conn).max_daily_loss_rupees * 100
    session = active(conn)  # ponytail: no open session -> the default session limit, never "unlimited"
    return (settings_of(session) if session else SessionSettings()).max_daily_loss_rupees * 100


def _key(ledger, day):
    return f"daily_loss_breach:{ledger}:{day}"


def breached(conn, ledger, day) -> bool:
    return conn.execute("SELECT 1 FROM settings WHERE key=?", (_key(ledger, day),)).fetchone() is not None


def record_breach(conn, ledger, day, detail) -> None:
    conn.execute("INSERT OR IGNORE INTO settings(key,value) VALUES (?,?)", (_key(ledger, day), json.dumps(detail)))


def check_buy(conn, ledger, now, *, marks=None, prev_closes=None, pending_charges=0, record=True) -> dict:
    """Verdict for a new BUY on `ledger`. Every holding is marked (caller marks win over marks_for_holdings); any
    unpriced holding blocks. record=True stores a fresh loss breach in the caller's transaction."""
    pnl = daily_pnl(conn, ledger, now, marks_for_holdings(conn, ledger, now)[0] | (marks or {}), prev_closes)
    total, limit = pnl["total"] - pending_charges, limit_paise(conn, ledger)
    label = ledger.capitalize()
    reason, fresh = None, False
    # unpriced first: an unmarked holding counts as 0, so its hidden gain could fake a breach that can't be undone
    unpriced = [c["symbol"] for c in pnl["components"] if "mark_unavailable" in c["flags"]]
    earlier = breached(conn, ledger, pnl["day"])
    if earlier:
        reason = f"{label} daily loss limit was reached on {pnl['day']} IST; new buys stay blocked until the next IST trading day"
    elif unpriced:
        reason = f"Price unavailable for held {', '.join(unpriced)}: {ledger} daily loss cannot be checked"
    elif -total >= limit:
        reason, fresh = f"{label} daily loss limit reached", True
        if record:
            record_breach(conn, ledger, pnl["day"], {"total_paise": total, "limit_paise": limit})
    return {"ok": reason is None, "reason": reason, "breach": earlier or fresh, "ledger": ledger,
            "day": pnl["day"], "total_paise": total,
            "limit_paise": limit, "pnl": pnl}


def persist_breach(fn):
    """The order transaction rolls back when a BUY is blocked; store the breach on a fresh connection afterwards."""
    @wraps(fn)
    def wrapper(store, *args, **kwargs):
        try:
            return fn(store, *args, **kwargs)
        except DailyLossBlocked as error:
            v = error.verdict
            if not v["breach"]:  # a missing price blocks the BUY but is not a loss breach
                raise
            with store.connect() as conn:
                record_breach(conn, v["ledger"], v["day"], {"total_paise": v["total_paise"], "limit_paise": v["limit_paise"]})
            raise
    return wrapper
