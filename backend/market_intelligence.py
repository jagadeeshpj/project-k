"""Paced, read-only cash-equity discovery and independent opportunity checks."""

import asyncio
from datetime import datetime
import json
from math import ceil, isfinite, log10, tanh
from time import time

from fastapi.concurrency import run_in_threadpool

from backend.lifecycle import active_session, cached, day_key, entry_cutoff
from backend.discovery_policy import active_exchange, filter_quote, next_batch, policy_for, primary_listings, quote_state, roster, synchronize
from backend.upstox import FULL_QUOTES_PATH, READ_LIMITS, MarketError, effective_parallel_batches, load_settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS market_observations (
    session_id TEXT NOT NULL REFERENCES trading_sessions(id), symbol TEXT NOT NULL,
    retrieved INTEGER NOT NULL, reason TEXT, quote TEXT, PRIMARY KEY(session_id,symbol)
);
CREATE TABLE IF NOT EXISTS session_scan_state (
    session_id TEXT PRIMARY KEY REFERENCES trading_sessions(id), eligible INTEGER NOT NULL,
    batch TEXT NOT NULL, cycle INTEGER NOT NULL, market_regime TEXT, updated INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS opportunity_records (
    id TEXT PRIMARY KEY REFERENCES research_tasks(id), session_id TEXT NOT NULL REFERENCES trading_sessions(id),
    symbol TEXT NOT NULL, discovered INTEGER NOT NULL, market_at INTEGER, evidence_at INTEGER,
    started INTEGER, completed INTEGER, expires INTEGER NOT NULL, reference_paise INTEGER,
    strategy TEXT NOT NULL, state TEXT NOT NULL, reason TEXT, rating REAL,
    execution_check_at INTEGER, execution_price_paise INTEGER, evidence_links TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS opportunities_session ON opportunity_records(session_id,state,discovered);
CREATE TABLE IF NOT EXISTS session_equity_samples (
    session_id TEXT NOT NULL REFERENCES trading_sessions(id), stamp INTEGER NOT NULL,
    equity_paise INTEGER NOT NULL, PRIMARY KEY(session_id,stamp)
);
"""


def number(value):
    try:
        numeric = float(value)
        return numeric if isfinite(numeric) else None
    except (ValueError, TypeError, OverflowError):
        return None


def exchange_timestamp(value):
    numeric = number(value)
    if numeric is not None:
        return numeric / 1000
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.timestamp() if stamp.tzinfo is not None else None
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def quote_data(record, now):
    if not isinstance(record, dict):
        return None, "Quote unavailable"
    price, previous, volume = (number(record.get(key)) for key in ("last_price", "prev_close_price", "volume"))
    traded = exchange_timestamp(record.get("last_trade_time"))
    if price is None or price <= 0 or traded is None or not 0 < traded <= now + 5:
        return None, "Quote price or timestamp unavailable"
    depth = record.get("depth") or {}
    levels = {}
    for side in ("buy", "sell"):
        orders = depth.get(side, []) if isinstance(depth, dict) else []
        levels[side] = [(value, int(size)) for item in orders[:5] if isinstance(item, dict)
                        and (value := number(item.get("price"))) and value > 0
                        and (size := number(item.get("quantity"))) and size > 0 and size.is_integer()] if isinstance(orders, list) else []
    bid, bid_quantity = max(levels["buy"], default=(None, None))
    ask, ask_quantity = min(levels["sell"], default=(None, None))
    spread = (ask - bid) / ((ask + bid) / 2) if bid and ask and ask >= bid else None
    floor, ceiling = (number(record.get(k)) for k in ("lower_circuit_limit", "upper_circuit_limit"))
    turnover = price * volume if volume is not None and volume >= 0 else None
    move = (price / previous - 1) * 100 if previous and previous > 0 else None
    quote = {"price": price, "trade_time": traded, "exchange_ltt": traded, "fetched_at": now,
             "provider_at": exchange_timestamp(record.get("timestamp")),
             "change_pct": move, "turnover": turnover, "bid": bid, "ask": ask,
             "volume": int(volume) if volume is not None and volume >= 0 and volume.is_integer() else None,
             "instrument_key": record.get("instrument_token"),
             "bid_quantity": bid_quantity, "ask_quantity": ask_quantity,
             "spread": spread, "lower_circuit": floor, "upper_circuit": ceiling,
             "bid_levels": levels["buy"], "source": "REST_OBSERVED"}
    if volume == 0:
        return quote, "No traded volume"
    return quote, "Last trade older than 60 seconds" if now - quote["trade_time"] > 60 else quote_rejection(quote)


def quote_rejection(quote):
    if quote["spread"] is None:
        return "Two-sided order book unavailable"
    if quote["spread"] > .005:
        return "Bid-ask spread exceeds 0.5%"
    if quote["turnover"] is None or quote["turnover"] < 500_000:
        return "Recorded turnover below ₹500,000"
    floor, ceiling = quote["lower_circuit"], quote["upper_circuit"]
    if floor is None or ceiling is None or not 0 < floor < ceiling:
        return "Circuit limits unavailable"
    if not floor * 1.001 < quote["price"] < ceiling * .999:
        return "Price near an exchange circuit limit"
    if quote["change_pct"] is None:
        return "Previous close unavailable"
    return None


def regime(rows):
    moves = [quote["change_pct"] for quote in rows if quote and quote["change_pct"] is not None]
    return market_regime(len(moves), sum(move > 0 for move in moves))


def market_regime(count, advances):
    if count < 30:
        return None
    positive = advances / count
    return "BROAD_ADVANCE" if positive >= .65 else "BROAD_DECLINE" if positive <= .35 else "MIXED"


def rank_factors(quote, market_regime):
    # Compare observed momentum, traded turnover and the cost of crossing the spread.
    momentum = 38 * tanh(quote["change_pct"] / 4.75)
    liquidity = 18 * tanh(max(0, log10(quote["turnover"]) - 5.5) * 7 / 18)
    return {"baseline": 48, "momentum": momentum, "turnover": liquidity, "spread": -quote["spread"] * 2000,
            "regime": -12 if market_regime == "BROAD_DECLINE" else 0}


def rank_quote(quote, market_regime):
    score = sum(rank_factors(quote, market_regime).values())
    return round(max(0, score if score <= 90 else 90 + 10 * tanh((score - 90) / 10)), 1)


def rank_history(metrics, long_term=False):
    """Rank realized daily observations without assigning points for missing evidence."""
    move = metrics.get("return_126_sessions_pct") if long_term else metrics.get("return_pct")
    if move is None:
        move = metrics.get("return_pct")
    trend = metrics.get("trend_distance_pct")
    turnover = metrics.get("median_daily_turnover")
    volatility = metrics.get("bar_volatility_pct")
    if any(value is None for value in (move, trend, turnover, volatility)) or turnover <= 0:
        return None
    momentum = 30 * tanh(move * (.6 if long_term else 1.7) / 30)
    liquidity = 10 * tanh(max(0, log10(turnover) - 5.6) / 2)
    volume = metrics.get("relative_volume")
    participation = 3 * tanh(log10(volume)) if volume and volume > 0 else 0
    return round(max(0, 45 + momentum + 12 * tanh(trend / 12) + liquidity + participation - min(14, volatility)), 2)


def historical_rating(body, long_term):
    try:
        return rank_history(json.loads(body), bool(long_term)) if body else None
    except (AttributeError, TypeError, ValueError):
        return None


def collect(market, settings, batch, *, priority=False):
    reverse = {row["instrument_key"]: symbol for symbol, row in batch.items()}
    options = {"priority": True} if priority else {}
    response = market.get(settings, FULL_QUOTES_PATH, {"instrument_key": ",".join(reverse)}, **options)
    if not isinstance(response, dict):
        raise MarketError("Unexpected Upstox market quotes response", 502)
    mapped = {record.get("instrument_token"): record for record in response.values() if isinstance(record, dict)
              and isinstance(record.get("instrument_token"), str)}
    fetched = time()
    rows = {}
    for key, symbol in reverse.items():
        quote, reason = quote_data(mapped.get(key), fetched)
        if quote and not reason and not batch[symbol].get("autonomous_eligible", True):
            reason = "Exchange series or lot size requires manual review"
        rows[symbol] = (quote, reason)
    return int(fetched), rows


def observation_update(table, received_column):
    """Keep the newer market observation when an older response finishes late."""
    return f"""quote=CASE WHEN excluded.quote IS NULL AND {table}.quote IS NOT NULL
                    THEN json_set({table}.quote,'$.fetched_at',COALESCE({table}.quote->>'fetched_at',{table}.{received_column}))
                    ELSE excluded.quote END,reason=excluded.reason
        WHERE excluded.quote IS NULL OR {table}.quote IS NULL OR
           (excluded.quote->>'trade_time', excluded.quote->>'fetched_at') >=
           ({table}.quote->>'trade_time', COALESCE({table}.quote->>'fetched_at',{table}.{received_column}))
           AND (excluded.quote->>'trade_time'<>{table}.quote->>'trade_time' OR excluded.quote->>'provider_at' IS NULL
                OR {table}.quote->>'provider_at' IS NULL OR excluded.quote->>'provider_at'>={table}.quote->>'provider_at')"""


def validate_candidate(market, store, row, evidence, tick, *, execution=None):
    if not tick or tick.get("source") != "LIVE":
        return "Fresh streaming price unavailable"
    if not 0 <= time() - float(tick["trade_time"]) <= 45:
        return "Streaming price expired"
    price = tick["price"]
    if abs(price / row["price"] - 1) > .005:
        return "Price moved more than 0.5% after discovery"
    market_evidence = evidence.get("market", {})
    if market_evidence.get("indicators", {}).get("completed_bars", 0) < 8:
        return "Insufficient completed intraday bars"
    if any(item.get("conflict") for item in evidence.get("public_intelligence", [])):
        return "Conflicting public evidence"
    settings = load_settings(store)
    symbol = row["symbol"]
    key = market.symbol_key(settings, symbol)
    with market.lock:
        if not market.catalog.get(symbol, {}).get("autonomous_eligible", False):
            return "Exchange series or lot size requires manual review"
    _, fresh = collect(market, settings, {symbol: {"instrument_key": key}}, priority=True)
    quote, reason = fresh[symbol]
    if reason:
        return reason
    if abs(quote["price"] / price - 1) > .0025:
        return "REST and streaming prices disagree"
    if quote["spread"] + .0007 >= .01 or row.get("market_regime") == "BROAD_DECLINE" and rank_quote(quote, "BROAD_DECLINE") < 85:
        return "Market regime or estimated execution costs invalidate the setup"
    if not quote["lower_circuit"] * 1.001 < quote["ask"] < quote["upper_circuit"] * .999:
        return "Executable ask is near an exchange circuit limit"
    if execution is not None:
        execution.update(quote)
    return None


def recover_discovery_checkpoint(conn, day: str) -> dict:
    """Repair corrupt/interrupted discovery checkpoint batch JSON and invalid/negative ordinal."""
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    row = conn.execute(
        "SELECT ordinal, batch FROM discovery_checkpoints WHERE day=?",
        (day,),
    ).fetchone()
    if row is None:
        return {"day": day, "repaired": False, "actions": []}
    ordinal, batch = row[0], row[1]
    actions: list[str] = []
    new_batch = batch
    try:
        parsed = json.loads(batch) if isinstance(batch, str) else None
    except (ValueError, TypeError):
        parsed = None
    if not isinstance(parsed, list):
        new_batch = "[]"
        actions.append("reset_corrupt_batch")
    new_ordinal = ordinal
    if isinstance(ordinal, bool) or not isinstance(ordinal, int):
        try:
            numeric = float(ordinal)
            new_ordinal = max(0, int(numeric)) if isfinite(numeric) else 0
        except (ValueError, TypeError, OverflowError):
            new_ordinal = 0
        actions.append("clamped_ordinal")
    elif ordinal < 0:
        new_ordinal = 0
        actions.append("clamped_ordinal")
    if actions:
        conn.execute(
            "UPDATE discovery_checkpoints SET batch=?, ordinal=? WHERE day=?",
            (new_batch, new_ordinal, day),
        )
    return {"day": day, "repaired": bool(actions), "actions": actions}


def scan_view(conn, session_id):
    state = conn.execute("SELECT * FROM session_scan_state WHERE session_id=?", (session_id,)).fetchone()
    if not state:
        return {"eligible": None, "scanned": 0, "attempted": 0, "coverage": None, "attempt_coverage": None,
                "fresh": 0, "stale": 0, "missing": 0, "filters": {},
                "batch": [], "market_regime": None, "cycle": 0, "observed": None}
    counts = dict.fromkeys(("ACTIVE", "ILLIQUID_NO_RECENT_TRADE", "FEED_STALE", "UNAVAILABLE"), 0)
    now = time()
    for fetched, traded, volume, reason in conn.execute("""SELECT CASE WHEN quote IS NOT NULL THEN COALESCE(quote->>'fetched_at',retrieved) END,
                quote->>'trade_time',quote->>'volume',reason FROM market_observations WHERE session_id=?""", (session_id,)):
        counts[quote_state(fetched, traded, volume, now, reason)] += 1
    fresh, illiquid, feed_stale, missing = counts.values()
    scanned = fresh + illiquid + feed_stale
    attempted = scanned + missing
    filters = dict(conn.execute("""SELECT reason,COUNT(*) FROM market_observations WHERE session_id=?
                                    AND reason IS NOT NULL GROUP BY reason ORDER BY COUNT(*) DESC""", (session_id,)))
    return {"eligible": state["eligible"], "scanned": scanned, "attempted": attempted,
            "coverage": round(scanned / state["eligible"] * 100, 1) if state["eligible"] else None,
            "attempt_coverage": round(attempted / state["eligible"] * 100, 1) if state["eligible"] else None,
            "fresh": fresh, "stale": illiquid + feed_stale, "missing": missing, "illiquid": illiquid,
            "feed_stale": feed_stale, "fetched_ok": fresh + illiquid,
            "filters": filters, "batch": json.loads(state["batch"]), "market_regime": state["market_regime"],
            "cycle": state["cycle"], "observed": state["updated"]}


class MarketDiscovery:
    def __init__(self, market):
        self.market = market
        self.day = None
        self.catalog = {}
        self.catalog_exchange = None
        self.next_batch = 0
        self.next_catalog = 0
        self.next_subscription = 0
        self.last_scan = None
        self.revision = 0
        self.batch_ready = asyncio.Event()

    def candidates(self, store, session_id):
        now = time()
        with store.connect() as conn:
            state = conn.execute("SELECT market_regime FROM session_scan_state WHERE session_id=?", (session_id,)).fetchone()
            market = state[0] if state else None
            rows = conn.execute("""SELECT symbol,quote,retrieved FROM market_observations WHERE session_id=?
                                  AND reason IS NULL AND retrieved>=?""", (session_id, int(now) - 60)).fetchall()
        result = []
        for row in rows:
            quote = json.loads(row["quote"])
            if quote_state(quote.get("fetched_at", row["retrieved"]), quote["trade_time"], quote.get("volume"), now) == "ACTIVE":
                result.append({"symbol": row["symbol"], **quote, "momentum_score": rank_quote(quote, market),
                               "score_factors": {key: round(value, 3) for key, value in rank_factors(quote, market).items()},
                               "market_regime": market, "retrieved_at": row["retrieved"], "ranked_at": now})
        return sorted(result, key=lambda row: (-row["momentum_score"], row["spread"], -row["turnover"],
                                               -row["change_pct"], -row["trade_time"], row["symbol"]))

    async def refresh_catalog(self, store, settings):
        today = day_key()
        with store.connect() as conn:
            focus = active_exchange(conn)
        if self.day != today or self.catalog_exchange != focus or time() >= self.next_catalog:
            if focus in ("NSE", "BSE"):
                scoped_settings = settings.model_copy(update={"exchange": focus})
                self.catalog = await run_in_threadpool(self.market.instrument_catalog, scoped_settings, all_exchanges=False)
                sync_exchanges = (focus,)
            else:
                self.catalog = await run_in_threadpool(self.market.instrument_catalog, settings, all_exchanges=True)
                sync_exchanges = None
            if not self.catalog:
                raise MarketError("The official equity catalog returned no eligible listings")
            with store.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                synchronize(conn, self.catalog, today, exchanges=sync_exchanges)
                conn.executemany("INSERT OR REPLACE INTO instrument_sectors VALUES(?,?,?,CURRENT_TIMESTAMP)",
                    [(row["instrument_key"], row["sector"], row.get("industry")) for row in self.catalog.values()
                     if isinstance(row.get("sector"), str) and row["sector"].strip()])
            self.day = today
            self.catalog_exchange = focus
            self.next_catalog = time() + 900

    async def perform(self, store, session, settings, opened=None, *, parallel=1):
        await self.refresh_catalog(store, settings)
        started = time()
        day = self.day
        identifier = session["id"] if session else None
        with store.connect() as conn:
            policy = policy_for(conn)
            focus = active_exchange(conn)
            if focus in ("NSE", "BSE") and policy.exchange != focus:
                policy = policy.model_copy(update={"exchange": focus})
            selected = roster(conn, self.catalog, policy)
            primary = primary_listings(selected, policy.exchange)
            eligible_now = {symbol: row for symbol, row in selected.items()
                            if opened is None or row["instrument_key"].split("_", 1)[0] in opened}
            planned = next_batch(conn, eligible_now, day, settings.scan_batch_size * parallel)
            if not planned:
                return
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("""INSERT INTO discovery_checkpoints VALUES(?,0,?,NULL,NULL,?,?,?,0)
                ON CONFLICT(day) DO UPDATE SET batch=excluded.batch""",
                (day, json.dumps(planned[:24]), int(started), len(selected), policy.model_dump_json()))
        size = settings.scan_batch_size
        batches = [planned[index:index + size] for index in range(0, len(planned), size)]
        pending = [asyncio.create_task(run_in_threadpool(collect, self.market, settings,
                                                        {symbol: selected[symbol] for symbol in batch})) for batch in batches]
        failure = None
        try:
            for result in asyncio.as_completed(pending):
                try:
                    observed, received = await result
                except MarketError as error:
                    if failure is None or error.status == 429:
                        failure = error
                    continue
                rotate = observed >= self.next_subscription and hasattr(self.market, "set_discovery_priorities")
                breadth = await run_in_threadpool(self.commit_batch, store, day, identifier, selected, primary, policy,
                                                  settings, observed, received)
                self.last_scan = max(self.last_scan or 0, observed)
                self.revision += 1
                self.batch_ready.set()
                if rotate:
                    self.next_subscription = observed + 30

                    def priorities():
                        with store.connect() as conn:
                            return (self.stream_priorities(conn, day, observed, breadth, eligible_now, settings.universe_limit),
                                    next_batch(conn, eligible_now, day, settings.universe_limit))
                    self.market.set_discovery_priorities(*(await run_in_threadpool(priorities)))
            if failure:
                raise failure
        finally:
            for job in pending:
                if not job.done():
                    job.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            with store.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("""UPDATE discovery_checkpoints SET batch='[]',observed_seconds=observed_seconds+?
                                WHERE day=?""", (max(time() - started, settings.scan_interval_seconds), day))

    def commit_batch(self, store, day, identifier, selected, primary, policy, settings, now, received):
        observations = [(symbol, quote, filter_quote(policy, quote, reason) or
                         ("Non-primary execution listing" if selected[symbol]["instrument_key"] not in primary else None))
                        for symbol, (quote, reason) in received.items()]
        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            checkpoint = conn.execute("SELECT * FROM discovery_checkpoints WHERE day=?", (day,)).fetchone()
            first = checkpoint["ordinal"]
            conn.executemany("""INSERT INTO discovery_visits VALUES(?,?,?,?,?,?,?) ON CONFLICT(day,instrument_key) DO UPDATE SET
                symbol=excluded.symbol,ordinal=excluded.ordinal,observed=excluded.observed,
                """ + observation_update("discovery_visits", "observed"),
                [(day, selected[symbol]["instrument_key"], symbol, first + index, now, json.dumps(value) if value else None, reason)
                 for index, (symbol, value, reason) in enumerate(observations, 1)])
            current_policy = policy.model_dump_json()
            same = checkpoint["policy"] == current_policy and checkpoint["eligible"] == len(selected)
            last_full = checkpoint["completed_at"] if same else None
            if not last_full:
                present = {row[0] for row in conn.execute("SELECT instrument_key FROM discovery_visits WHERE day=?", (day,))}
                if all(record["instrument_key"] in present for record in selected.values()):
                    last_full = now
            count, advances = conn.execute("""SELECT COUNT(*),COUNT(CASE WHEN quote->>'change_pct'>0 THEN 1 END)
                FROM discovery_visits WHERE day=? AND observed>=? AND quote->>'trade_time' BETWEEN ? AND ?
                AND quote->>'change_pct' IS NOT NULL""", (day, now - 120, now - 120, now + 5)).fetchone()
            breadth = market_regime(count, advances)
            conn.execute("""UPDATE discovery_checkpoints SET ordinal=?,completed_at=?,next_at=?,updated=MAX(updated,?),
                eligible=?,policy=? WHERE day=?""",
                (first + len(observations), last_full, now + settings.scan_interval_seconds, now, len(selected), current_policy, day))
            if identifier:
                conn.executemany("""INSERT INTO market_observations VALUES(?,?,?,?,?)
                    ON CONFLICT(session_id,symbol) DO UPDATE SET retrieved=excluded.retrieved,
                    """ + observation_update("market_observations", "retrieved"),
                    [(identifier, symbol, now, reason, json.dumps(value) if value else None) for symbol, value, reason in observations])
                conn.execute("""INSERT INTO session_scan_state VALUES(?,?,'[]',1,?,?) ON CONFLICT(session_id) DO UPDATE SET
                    eligible=excluded.eligible,batch=excluded.batch,market_regime=excluded.market_regime,updated=MAX(updated,excluded.updated)""",
                    (identifier, len(selected), breadth, now))
                if not first or checkpoint["updated"] // 60 != now // 60 or not checkpoint["completed_at"] and last_full:
                    store.audit("market_batch_scanned", {**scan_view(conn, identifier), "session_id": identifier}, conn)
        return breadth

    @staticmethod
    def stream_priorities(conn, day, now, breadth, eligible, limit):
        chosen = {row[0]: "Open paper position" for row in conn.execute("SELECT symbol FROM positions ORDER BY symbol")}
        for row in conn.execute("""SELECT DISTINCT symbol FROM opportunity_records WHERE expires>? AND state IN ('RESEARCHING','APPROVED','VALIDATED')""", (now,)):
            chosen.setdefault(row[0], "Current opportunity review")
        for row in conn.execute("""SELECT DISTINCT e.symbol FROM intel_events e JOIN intel_evidence i ON i.event_id=e.id
                                   WHERE e.materiality>=65 AND e.updated_at>? AND i.verified=1 LIMIT 30""", (now-3600,)):
            if row[0] in eligible:
                chosen.setdefault(row[0], "Verified material corporate event")
        baselines = {row["instrument_key"]: row for row in conn.execute("""
            WITH bars AS (
                SELECT key.instrument_key, bar.high,bar.volume,
                       ROW_NUMBER() OVER (PARTITION BY key.instrument_key ORDER BY bar.time DESC) AS recent
                FROM discovery_visits key JOIN candle_cache_bars bar USING(instrument_key)
                WHERE key.day=? AND key.observed>=? AND key.reason IS NULL AND bar.interval='1d' AND bar.trade_date<?
            )
            SELECT instrument_key,MAX(high) AS resistance,AVG(volume) AS average_volume
            FROM bars WHERE recent<=20 GROUP BY instrument_key HAVING COUNT(*)=20
        """, (day, now-60, day))}
        scores = []
        for row in conn.execute("""SELECT symbol,instrument_key,quote FROM discovery_visits
                                   WHERE day=? AND observed>=? AND reason IS NULL AND quote IS NOT NULL""", (day, now-60)):
            if row["symbol"] in eligible:
                quote = json.loads(row["quote"])
                if not -5 <= now - quote["trade_time"] <= 60:
                    continue
                score, reason = rank_quote(quote, breadth), "Observed momentum and liquidity"
                baseline = baselines.get(row["instrument_key"])
                if baseline and (quote["volume"] or 0) >= 1.5 * max(1, baseline["average_volume"]):
                    score, reason = max(score, 70), "Volume exceeds 150% of the prior 20-session daily average"
                elif baseline and baseline["resistance"] > 0 and .99 <= quote["price"] / baseline["resistance"] <= 1.01:
                    score, reason = max(score, 65), "Within 1% of the prior 20-session high"
                scores.append((score, row["symbol"], reason))
        for score, symbol, reason in sorted(scores, reverse=True)[:min(50, limit // 3)]:
            if score >= 65:
                chosen.setdefault(symbol, reason)
        return chosen

    def open_exchanges(self, store, settings, now):
        with self.market.lock:
            segments = dict(self.market.segments)
        if all(venue + "_EQ" in segments for venue in ("NSE", "BSE")):
            return {venue for venue in ("NSE", "BSE") if segments[venue + "_EQ"] == "NORMAL_OPEN"}
        missing = [venue for venue in ("NSE", "BSE") if venue + "_EQ" not in segments]
        timings = cached(store, "market-discovery-hours:" + day_key(now),
                         lambda: self.market.get(settings, "/v2/market/timings/" + day_key(now)), 300)
        scheduled = {item.get("exchange") for item in timings if isinstance(item, dict)
                     and isinstance(item.get("start_time"), (int,float)) and isinstance(item.get("end_time"), (int,float))
                     and item["start_time"] <= now * 1000 < item["end_time"]} if isinstance(timings, list) else set()
        return {venue for venue in ("NSE", "BSE") if segments.get(venue + "_EQ") == "NORMAL_OPEN"} | (scheduled & set(missing))

    async def run(self, store, shutdown):
        failure = 0
        while not shutdown.is_set():
            session = active_session(store)
            now = time()
            if now >= self.next_batch:
                settings = load_settings(store)
                parallel = effective_parallel_batches(settings)
                window, _, ordinary = READ_LIMITS[-1]
                # Leave room for candle and corporate-data reads in the ordinary tier.
                self.next_batch = now + max(settings.scan_interval_seconds, ceil(parallel * window / (ordinary * .65)))
                try:
                    if settings.enabled and store.setting("shutdown_prepared") != "true":
                        opened = await run_in_threadpool(self.open_exchanges, store, settings, now)
                        if opened:
                            trading = session if session and session["state"] == "ACTIVE" and now < entry_cutoff(session) else None
                            await self.perform(store, trading, settings, opened, parallel=parallel)
                        elif now >= self.next_catalog:
                            await self.refresh_catalog(store, settings)
                        if hasattr(self.market, "refresh_calendar"):
                            try:
                                await run_in_threadpool(self.market.refresh_calendar, store, settings)
                            except MarketError:
                                pass  # Unknown holidays remain unresolved and candle requests retain normal validation.
                    failure = 0
                except (MarketError, ValueError, OSError) as error:
                    failure += 1
                    auth_err = getattr(error, "status", 0) in (401, 403)
                    backoff = 300 if auth_err else (getattr(error, "retry_after", None) or min(120, 2 ** min(7, failure)))
                    self.next_batch = max(self.next_batch, now + backoff)
                    store.audit("market_scan_error", {"session_id": session["id"] if session else None,
                                                      "rate_limited": getattr(error, "status", 0) == 429,
                                                      "auth_failed": auth_err})
            try:
                await asyncio.wait_for(shutdown.wait(), timeout=1)
            except TimeoutError:
                pass
