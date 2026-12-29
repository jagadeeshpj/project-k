"""Seed a TEMP database with a deterministic, clearly-labelled DEMO dataset (testing only; never real data).

Usage: python scripts/demo_seed.py --db <temp-db-path> [--as-of EPOCH]

Everything is generated locally from a seeded RNG (stdlib only, no network). Every row is identifiable:
  * candles / sectors      instrument_key starts with ``DEMO_SIMULATED|``
  * decisions              every specialist report has ``source = "DEMO_SIMULATED"`` and a ``[DEMO]`` rationale
  * verdicts               research_id = ``DEMO_SIMULATED``
  * opportunities/tasks    strategy / evidence_version = ``DEMO_SIMULATED``; session/run ids start with ``demo-``
  * activity events        dedupe starts with ``demo:`` and the message starts with ``[DEMO]``
  * tracked / holds        source = ``DEMO_SIMULATED`` / reason starts with ``[DEMO]``
  * paper positions        real paper fills (core.execute); their order ids live in settings key ``demo_seed_manifest``
The target must be a database inside the OS temp dir; ``data/nexus.db`` and anything else is refused.
"""
import argparse
import json
import math
import os
import random
import statistics
import sys
import tempfile
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

MARK = "DEMO_SIMULATED"
KEY = MARK + "|"
MANIFEST = "demo_seed_manifest"
SEED = 20261211
IST = timezone(timedelta(hours=5, minutes=30))

# symbol: (name, sector, start price, annual drift, annual vol, end-price anchor or None)
UNIVERSE = {
    "RELIANCE": ("Reliance Industries", "Energy", 2400, 0.12, 0.24, 2980.0),
    "TCS": ("Tata Consultancy Services", "Information technology", 3700, 0.06, 0.22, 4125.0),
    "INFY": ("Infosys", "Information technology", 1500, 0.15, 0.27, 1850.0),
    "HDFCBANK": ("HDFC Bank", "Financials", 1500, 0.08, 0.20, 1710.0),
    "ICICIBANK": ("ICICI Bank", "Financials", 1000, 0.22, 0.23, 1360.0),
    "ITC": ("ITC", "Consumer staples", 400, 0.14, 0.19, None),
    "SBIN": ("State Bank of India", "Financials", 600, 0.25, 0.30, None),
    "LT": ("Larsen and Toubro", "Industrials", 3000, 0.18, 0.26, None),
    "WIPRO": ("Wipro", "Information technology", 480, -0.05, 0.29, None),
    "BHARTIARTL": ("Bharti Airtel", "Communication", 900, 0.30, 0.25, None),
    "AXISBANK": ("Axis Bank", "Financials", 1000, 0.05, 0.28, None),
    "KOTAKBANK": ("Kotak Mahindra Bank", "Financials", 1800, -0.02, 0.22, None),
    "HINDUNILVR": ("Hindustan Unilever", "Consumer staples", 2500, -0.04, 0.17, None),
    "MARUTI": ("Maruti Suzuki", "Automobile", 10500, 0.16, 0.27, None),
    "SUNPHARMA": ("Sun Pharmaceutical", "Healthcare", 1300, 0.28, 0.24, None),
    "TATAMOTORS": ("Tata Motors", "Automobile", 800, 0.10, 0.40, None),
    "ONGC": ("Oil and Natural Gas Corp", "Energy", 230, 0.20, 0.33, None),
    "NTPC": ("NTPC", "Utilities", 310, 0.24, 0.26, None),
    "TITAN": ("Titan Company", "Consumer discretionary", 3200, 0.09, 0.30, None),
    "ASIANPAINT": ("Asian Paints", "Consumer discretionary", 3000, -0.08, 0.25, None),
}
ROLES = ["Momentum", "News", "Fundamental Research", "Quantitative", "Critical Review"]
# executed through core.execute at the fixture quote (INSTRUMENTS); symbol: (quantity, stop, target)
POSITIONS = {"INFY": (1, 1760.0, 2000.0), "ICICIBANK": (1, 1290.0, 1480.0), "HDFCBANK": (1, 1640.0, 1830.0)}


def check_target(path):
    """Refuse the real DB or anything outside the OS temp dir. Returns the resolved Path."""
    p = Path(path).resolve()
    tmp = Path(tempfile.gettempdir()).resolve()
    if p.name.lower() == "nexus.db" or p == (ROOT / "data" / "nexus.db").resolve():
        raise SystemExit(f"refusing the real database: {p}")
    if tmp != p and tmp not in p.parents:
        raise SystemExit(f"refusing a database outside the temp dir ({tmp}): {p}")
    return p


def weekdays_back(end, count):
    days, d = [], end
    while len(days) < count:
        if d.weekday() < 5:
            days.append(d)
        d -= timedelta(days=1)
    return days[::-1]


def gen_candles(symbol, end, bars=520):
    """Geometric random walk, weekdays only, deterministic per (SEED, symbol). Returns list of bar dicts."""
    _name, _sector, start, mu, sigma, anchor = UNIVERSE[symbol]
    rng = random.Random(f"{SEED}:{symbol}")
    dt = 1 / 252
    closes, price = [], float(start)
    for _ in range(bars):
        price *= math.exp((mu - .5 * sigma ** 2) * dt + sigma * math.sqrt(dt) * rng.gauss(0, 1))
        closes.append(price)
    scale = (anchor / closes[-1]) if anchor else 1.0
    out, prev = [], closes[0] * scale
    for day, raw in zip(weekdays_back(end, bars), closes):
        close = raw * scale
        gap = prev * math.exp(rng.gauss(0, sigma * .15 * math.sqrt(dt)))
        wick = abs(rng.gauss(0, sigma * .4 * math.sqrt(dt))) * close
        base = max(1_000_000, int(3_000_000 * 400 / max(close, 100)))
        out.append({"date": day, "open": round(gap, 2), "high": round(max(gap, close) + wick, 2),
                    "low": round(min(gap, close) - wick, 2), "close": round(close, 2),
                    "volume": max(1000, int(base * math.exp(rng.gauss(0, .35))))})
        prev = close
    return out


def stamp(day):
    return int(datetime(day.year, day.month, day.day, tzinfo=IST).timestamp())


def metrics_of(bars):
    closes = [b["close"] for b in bars]
    rets = [closes[i] / closes[i - 1] - 1 for i in range(len(closes) - 20, len(closes))]
    last20 = bars[-20:]
    sma50 = sum(closes[-50:]) / 50
    return {"source": MARK, "close": closes[-1], "daily_change_pct": round((closes[-1] / closes[-2] - 1) * 100, 2),
            "median_daily_turnover": round(statistics.median(b["close"] * b["volume"] for b in last20), 2),
            "relative_volume": round(bars[-1]["volume"] / (sum(b["volume"] for b in last20) / 20), 2),
            "return_pct": round((closes[-1] / closes[-21] - 1) * 100, 2),
            "return_126_sessions_pct": round((closes[-1] / closes[-127] - 1) * 100, 2),
            "trend_distance_pct": round((closes[-1] / sma50 - 1) * 100, 2),
            "bar_volatility_pct": round(statistics.pstdev(rets) * 100, 2)}


def report(role, verdict, rationale, objections=()):
    return {"agent": role, "verdict": verdict, "score": {"BUY": 74, "HOLD": 52, "REJECT": 28}[verdict],
            "rationale": "[DEMO] " + rationale, "source": MARK, "objections": list(objections)}


def tables(conn):
    return [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' AND name NOT LIKE 'agent_memory_fts%' ORDER BY name")]


def seed(db, as_of=None, seed_positions=True):
    """Seed `db` (must be a temp DB). Returns a summary dict. Refuses to run twice on one DB."""
    path = check_target(db)
    from backend.core import Store, execute
    from backend.investor_gate import record_verdict
    from backend.lifecycle import SessionSettings
    from backend.research_state import ResearchSettings
    from backend import tracking
    store = Store(str(path))
    now = int(as_of if as_of is not None else time.time())
    today = datetime.fromtimestamp(now, IST).date()
    end = today - timedelta(days=1)
    while end.weekday() > 4:
        end -= timedelta(days=1)
    series = {s: gen_candles(s, end) for s in UNIVERSE}
    manifest = {"marker": MARK, "seeded_at": now, "orders": [], "positions": [], "audit_ids": [], "event_ids": []}
    with store.connect() as conn:
        if conn.execute("SELECT 1 FROM settings WHERE key=?", (MANIFEST,)).fetchone():
            raise SystemExit("demo data already seeded in this database; purge it first")
        conn.execute("BEGIN IMMEDIATE")
        # 1. daily candles where backend.forecast_routes reads them in demo mode (candle_cache_bars, interval 1d)
        for symbol, bars in series.items():
            key = KEY + symbol
            conn.executemany("INSERT INTO candle_cache_bars(instrument_key,interval,time,trade_date,open,high,low,close,volume) VALUES (?,?,?,?,?,?,?,?,?)",
                             [(key, "1d", stamp(b["date"]), b["date"].isoformat(), b["open"], b["high"], b["low"], b["close"], b["volume"]) for b in bars])
            conn.execute("INSERT INTO candle_cache_ranges VALUES (?,?,?,?)", (key, "1d", bars[0]["date"].isoformat(), bars[-1]["date"].isoformat()))
            conn.execute("INSERT INTO candle_cache_meta(instrument_key,interval,last_bar_date,bar_count,last_fetched_at,source) VALUES (?,?,?,?,?,?)",
                         (key, "1d", bars[-1]["date"].isoformat(), len(bars), datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds"), MARK))
            conn.execute("INSERT INTO instrument_sectors VALUES (?,?,?,?)", (key, UNIVERSE[symbol][1], None, datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds")))
        # 2. radar: a completed historical screening run (the radar's non-live data path)
        run = "demo-run-1"
        conn.execute("INSERT INTO research_runs(id,state,created,expires,ended,settings,calendar) VALUES (?,?,?,?,?,?,?)",
                     (run, "COMPLETED", now - 3600, now + 86400, now - 600,
                      ResearchSettings(mode="historical_screen").model_dump_json(),
                      json.dumps({"NSE": {"reference_date": end.isoformat(), "source": MARK}})))
        filtered = {"WIPRO": "[DEMO] Below the demo liquidity floor", "ONGC": "[DEMO] Series needs manual review"}
        finding_states = {"RELIANCE": "COMPLETE", "INFY": "COMPLETE", "SBIN": "REJECTED", "BHARTIARTL": "COMPLETE", "SUNPHARMA": "ANALYSING", "TATAMOTORS": "HELD"}
        from backend.market_intelligence import rank_history
        for symbol, bars in series.items():
            m = metrics_of(bars)
            if symbol in filtered:
                conn.execute("INSERT INTO historical_screen(run_id,symbol,instrument_key,name,state,at,score,metrics,reason) VALUES (?,?,?,?,?,?,?,?,?)",
                             (run, symbol, KEY + symbol, UNIVERSE[symbol][0], "FILTERED", now - 900, None, json.dumps(m), filtered[symbol]))
                continue
            conn.execute("INSERT INTO historical_screen(run_id,symbol,instrument_key,name,state,at,score,metrics) VALUES (?,?,?,?,?,?,?,?)",
                         (run, symbol, KEY + symbol, UNIVERSE[symbol][0], "RANKED", now - 900, rank_history(m), json.dumps(m)))
        for symbol, state in finding_states.items():
            votes = {"COMPLETE": ["APPROVE"] * 5, "REJECTED": ["APPROVE", "HOLD", "REJECT", "HOLD", "REJECT"],
                     "HELD": ["APPROVE", "APPROVE", "HOLD", "APPROVE", "HOLD"], "ANALYSING": ["APPROVE", "HOLD"]}[state]
            reports = [{"agent": r, "state": v, "objections": ["[DEMO] Valuation stretched"] if v != "APPROVE" else [], "source": MARK}
                       for r, v in zip(ROLES, votes)]
            conn.execute("""INSERT INTO historical_findings(run_id,symbol,started,completed,state,summary,evidence,reports)
                            VALUES (?,?,?,?,?,?,?,?)""", (run, symbol, now - 1500, None if state == "ANALYSING" else now - 700, state,
                                                          f"[DEMO] Simulated review outcome for {symbol}", json.dumps({"source": MARK}), json.dumps(reports)))
        # 3. a completed demo session with opportunity records and linked decisions (Decisions / Mission)
        sid = "demo-session-1"
        conn.execute("INSERT INTO trading_sessions(id,trading_day,state,started,ends,market_close,settings,opening,summary,ended) VALUES (?,?,?,?,?,?,?,?,?,?)",
                     (sid, end.isoformat(), "COMPLETED", now - 7200, now - 600, now - 600, SessionSettings().model_dump_json(),
                      json.dumps({"source": MARK}), json.dumps({"note": "[DEMO] simulated session", "source": MARK}), now - 600))
        plan = [  # symbol, action, state, score, votes, gate verdict for display, reason
            ("RELIANCE", "BUY", "VALIDATED", 76.0, ["BUY"] * 5, "PASS", "Passed every specialist and the investor gate"),
            ("INFY", "BUY", "VALIDATED", 71.5, ["BUY"] * 5, "PASS", "Passed every specialist and the investor gate"),
            ("TCS", "HOLD", "REJECTED", 55.0, ["BUY", "BUY", "HOLD", "BUY", "BUY"], "HOLD", "Investor gate: earnings data is stale"),
            ("SBIN", "WAIT", "EXPIRED", 48.0, ["BUY", "HOLD", "HOLD", "BUY", "BUY"], None, "Opportunity window expired before validation"),
            ("WIPRO", "REJECT", "REJECTED", 31.0, ["HOLD", "REJECT", "REJECT", "HOLD", "REJECT"], "INSUFFICIENT_DATA", "No earnings data on file"),
            ("TATAMOTORS", "SELL", "REJECTED", 38.0, ["REJECT", "HOLD", "REJECT", "HOLD", "REJECT"], None, "Specialists favour exiting the simulated position"),
            ("MARUTI", "HOLD", "REJECTED", 52.0, ["BUY", "HOLD", "BUY", "HOLD", "BUY"], None, "Two specialists want more evidence"),
            ("ICICIBANK", "HOLD", "REJECTED", 68.0, ["BUY", "BUY", "BUY", "HOLD", "BUY"], "PASS", "One specialist wants more evidence: all five approvals are required")]
        for i, (symbol, action, state, score, votes, gate, reason) in enumerate(plan):
            when = now - 6000 + i * 600
            reports = [report(r, v, f"{r} view on {symbol} (simulated)", ["Valuation stretched"] if v != "BUY" else []) for r, v in zip(ROLES, votes)]
            if gate:
                reports[-1]["gate"] = {"verdict": gate, "reasons": [] if gate == "PASS" else ["[DEMO] " + reason]}
            created = datetime.fromtimestamp(when, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            cur = conn.execute("INSERT INTO decisions(symbol,score,action,reports,created_at) VALUES (?,?,?,?,?)", (symbol, score, action, json.dumps(reports), created))
            tid = f"demo-task-{i}"
            conn.execute("""INSERT INTO research_tasks(id,session_id,agent,symbol,type,priority,created,expires,state,evidence_version,payload,idempotency_key,available_at)
                            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""", (tid, sid, "Momentum", symbol, "REVIEW", 1, when, when + 600, "DONE", MARK, json.dumps({"source": MARK}), f"demo:{tid}", when))
            conn.execute("""INSERT INTO opportunity_records(id,session_id,symbol,discovered,completed,expires,strategy,state,reason,rating,evidence_links)
                            VALUES (?,?,?,?,?,?,?,?,?,?,?)""", (tid, sid, symbol, when, when + 300, when + 600, MARK, state, "[DEMO] " + reason, score, "[]"))
            conn.execute("INSERT INTO research_decisions VALUES (?,?)", (tid, cur.lastrowid))
        # 4. activity events (Mission feed)
        events = [("session_started", "sessions", 1, "Simulated paper session started."), ("market_batch_scanned", "market", 0, "Scanned 20 demo instruments."),
                  ("candidate_discovered", "opportunities", 1, "RELIANCE entered the research shortlist."), ("agent_review_completed", "agents", 0, "Five specialists reviewed RELIANCE."),
                  ("risk_rejected", "rejections", 2, "TCS blocked by the investor gate: earnings data is stale."), ("opportunity_expired", "opportunities", 0, "SBIN opportunity expired."),
                  ("consensus_completed", "agents", 1, "INFY reached consensus BUY (paper)."), ("session_completed", "sessions", 1, "Simulated paper session completed.")]
        for i, (kind, cat, sev, msg) in enumerate(events):
            conn.execute("INSERT INTO workstation_events(session_id,created,severity,type,category,message,metadata,dedupe) VALUES (?,?,?,?,?,?,?,?)",
                         (sid, (now - 5400 + i * 600) * 1000, sev, kind.upper(), cat, "[DEMO] " + msg, json.dumps({"source": MARK}), f"demo:{i}"))
        # 5. investor verdicts (same helper the engine uses) and one hold, tracked instruments
        def verdict(symbol, v, state, reasons, age=0):
            result = {"verdict": v, "data_state": state, "reasons": ["[DEMO] " + r for r in reasons], "flags": [], "warnings": []}
            record_verdict(conn, symbol=symbol, issuer=None, result=result, original_reviews={}, forced=None, threshold_days=135,
                           now=now - age, candidate_id=f"demo-{symbol}", research_id=MARK)
        verdict("TCS", "HOLD", "STALE", ["Earnings data is stale"], 240)
        verdict("WIPRO", "INSUFFICIENT_DATA", "MISSING", ["No earnings data on file"], 180)
        verdict("MARUTI", "HOLD", "FRESH", ["Net profit fell year on year"], 120)
        verdict("SBIN", "INSUFFICIENT_DATA", "MISSING", ["No earnings data on file"], 60)
        conn.execute("INSERT INTO intel_holds(issuer,reason,created_at) VALUES (?,?,?)", ("TATAMOTORS", "[DEMO] Unverified public report; critical flag open", now - 900))
        for symbol, why in (("SUNPHARMA", "[DEMO] Strong 126-session trend in simulated history"), ("BHARTIARTL", "[DEMO] Liquid, steady uptrend in simulated history")):
            tracking.track(conn, symbol, why, source=MARK)
        conn.execute("COMMIT")
        if seed_positions:
            # PASS verdicts (5-minute TTL by design) then genuine paper fills through core.execute, as the API does in fixture mode.
            from backend import daily_loss
            from backend.core import INSTRUMENTS
            from backend.lifecycle import paise
            with store.connect() as c2:
                manifest["cash_before"] = c2.execute("SELECT value FROM settings WHERE key='cash'").fetchone()[0]
                before_audit = c2.execute("SELECT COALESCE(MAX(id),0) FROM audit_log").fetchone()[0]
                before_events = c2.execute("SELECT COALESCE(MAX(id),0) FROM workstation_events").fetchone()[0]
                before_orders = c2.execute("SELECT COALESCE(MAX(id),0) FROM orders").fetchone()[0]
                c2.execute("BEGIN IMMEDIATE")
                for symbol in POSITIONS:
                    record_verdict(c2, symbol=symbol, issuer=None, result={"verdict": "PASS", "data_state": "FRESH", "reasons": [], "flags": [], "warnings": []},
                                   original_reviews={}, forced=None, threshold_days=135, now=int(time.time()), candidate_id=f"demo-{symbol}", research_id=MARK)
                c2.execute("COMMIT")
            # Scoped fixture marks while seeding this temp DB so daily_loss.check_buy can price earlier demo fills.
            prev_marks = daily_loss.mark_source
            daily_loss.mark_source = lambda symbols: {s: paise(INSTRUMENTS[s]["price"]) for s in symbols if s in POSITIONS}
            try:
                for symbol, (qty, stop, target) in POSITIONS.items():
                    execute(store, symbol, "BUY", qty, INSTRUMENTS[symbol]["price"])  # plain paper fill, gate-checked like any manual buy
                    manifest["positions"].append(symbol)
            finally:
                daily_loss.mark_source = prev_marks
            with store.connect() as c2:  # protective-exit policy rows (stops/targets) only add protection
                c2.executemany("INSERT INTO managed_positions(symbol,stop,target) VALUES (?,?,?)", [(s, v[1], v[2]) for s, v in POSITIONS.items()])
            with store.connect() as c2:
                manifest["orders"] = [r[0] for r in c2.execute("SELECT id FROM orders WHERE id>? ORDER BY id", (before_orders,))]
                manifest["event_ids"] = [r[0] for r in c2.execute("SELECT id FROM workstation_events WHERE id>? ORDER BY id", (before_events,))]
                manifest["audit_ids"] = [r[0] for r in c2.execute("SELECT id FROM audit_log WHERE id>? ORDER BY id", (before_audit,))]
    with store.connect() as conn:
        conn.execute("INSERT INTO settings(key,value) VALUES (?,?)", (MANIFEST, json.dumps(manifest)))
    return {"db": str(path), "symbols": len(series), "bars": len(series["RELIANCE"]), "positions": manifest["positions"], "end": end.isoformat()}


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", required=True)
    parser.add_argument("--as-of", type=int, help="fixed epoch seconds for reproducible output")
    args = parser.parse_args()
    print(json.dumps(seed(args.db, args.as_of)))


if __name__ == "__main__":
    main()
