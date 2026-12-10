"""Sector coverage and chart events derived from recorded market evidence."""

from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
import json
from math import isfinite
import re
from time import time

from fastapi import APIRouter, HTTPException, Request
from backend.candle_cache import stats as cache_stats

from backend.intelligence import canonical_symbol, ingest, preferences as intelligence_preferences
from backend.intelligence_sources import action_items
from backend.lifecycle import IST, UNIVERSE_SYMBOL, cached
from backend.upstox import MarketError, load_settings
from backend.upstox_routes import localhost_settings


SECTOR_SNAPSHOT = "sector-daily-observations"


def sector_rows(observations, observed_at):
    sectors = defaultdict(list)
    for symbol, classification, quote in observations:
        change = quote.get("change_pct")
        if classification and isinstance(change, (int, float)) and isfinite(change):
            sectors[classification].append((symbol, change, quote.get("volume"), quote.get("price")))
    output = []
    for name, items in sorted(sectors.items()):
        volumes = [row[2] for row in items if type(row[2]) is int and row[2] >= 0]
        top = max(items, key=lambda row: row[1])
        bottom = min(items, key=lambda row: row[1])
        output.append({"sector": name, "instrument_count": len(items), "advancing": sum(row[1] > 0 for row in items),
                       "declining": sum(row[1] < 0 for row in items), "unchanged": sum(row[1] == 0 for row in items),
                       "avg_change_pct": round(sum(row[1] for row in items) / len(items), 2),
                       "total_volume": sum(volumes) if len(volumes) == len(items) else None,
                       "top_gainer": {"symbol": top[0], "change_pct": top[1]} if top[1] > 0 else None,
                       "top_loser": {"symbol": bottom[0], "change_pct": bottom[1]} if bottom[1] < 0 else None,
                       "observed_at": observed_at,
                       "members": [{"symbol": symbol, "change_pct": change, "volume": volume, "price": price}
                                   for symbol, change, volume, price in sorted(items, key=lambda row: (-row[1], row[0]))[:100]]})
    return output


MARKERS = {"buy": ("B", "#0ea5a0"), "sell": ("S", "#e06d61"), "result": ("R", "#8b90ec"),
           "dividend": ("D", "#d4a74d"), "split": ("SP", "#d4a74d"), "bonus": ("BO", "#d4a74d")}


def chart_markers(conn, symbol, isin=None):
    def marker(stamp, kind, text, date_only=False):
        label, color = MARKERS[kind]
        return {"time": int(stamp), "type": kind, "label": label, "tooltip": text, "color": color, "date_only": date_only}

    items = []
    for order in conn.execute("SELECT created_at,side,quantity,price_paise FROM orders WHERE symbol=? AND status='FILLED' ORDER BY id DESC LIMIT 400", (symbol,)):
        stamp = datetime.fromisoformat(order["created_at"])
        kind = order["side"].lower()
        if kind in {"buy", "sell"}:
            stamp = stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)
            items.append(marker(stamp.timestamp(), kind, f"Paper {kind} · {order['quantity']} shares at ₹{order['price_paise'] / 100:.2f}"))
    # Company events can apply at both venues when the evidence identifies the same issuer.
    evidence = conn.execute("""SELECT e.title,e.category,e.published_at,e.effective_at,
        EXISTS(SELECT 1 FROM intel_evidence proof WHERE proof.event_id=e.id AND proof.verified=1
            AND proof.metrics->>'publication_precision'='date') AS date_only FROM intel_events e
        WHERE (e.symbol=? OR e.symbol=? AND EXISTS(SELECT 1 FROM intel_evidence origin WHERE origin.event_id=e.id AND origin.origin=?))
        AND e.category IN ('results','announcement') AND EXISTS(SELECT 1 FROM intel_evidence proof WHERE proof.event_id=e.id AND proof.verified=1)
        AND NOT EXISTS(SELECT 1 FROM intel_holds WHERE issuer IN (?,?) AND cleared_at IS NULL)
        ORDER BY e.updated_at DESC LIMIT 200""", (symbol, canonical_symbol(symbol), "issuer:" + (isin or ""), canonical_symbol(symbol), isin)).fetchall()
    for event in evidence:
        if event["category"] == "results":
            if event["published_at"] is not None:
                items.append(marker(event["published_at"], "result", event["title"], bool(event["date_only"])))
            continue
        kind = next((tag for tag in ("dividend", "split", "bonus") if tag in event["title"].casefold()), None)
        if kind and event["effective_at"] is not None:
            items.append(marker(event["effective_at"], kind, event["title"], True))
    return sorted(items, key=lambda item: (item["time"], item["type"]))


def heatmap_universe(market, settings):
    with market.lock:
        catalog = {**market.catalog, **market.instruments}
        watched = list(market.instruments)
    if not watched:
        if not catalog:
            catalog = market.instrument_catalog(settings)
        from hashlib import sha256

        watched = sorted(catalog, key=lambda symbol: sha256(f"{datetime.now(IST).date()}:{catalog[symbol]['instrument_key']}".encode()).digest())[:12]
    return catalog, set(watched)


def refresh_sector_profiles(store, market, settings, catalog, watched):
    with store.connect() as conn:
        known = dict(conn.execute("SELECT instrument_key,sector FROM instrument_sectors"))
        recent = {row[0] for row in conn.execute("""SELECT key FROM research_cache
            WHERE expires>unixepoch() AND key LIKE 'sector-profile:%'""")}
    by_issuer = defaultdict(list)
    for symbol, row in catalog.items():
        key = row.get("instrument_key") or ""
        segment, _, isin = key.partition("|")
        if segment in {"BSE_EQ", "NSE_EQ"} and re.fullmatch(r"IN[A-Z0-9]{10}", isin):
            by_issuer[isin].append((symbol, key, row.get("sector")))
    attempts = 0
    classified = 0
    warnings = []
    for isin, entries in sorted(by_issuer.items(), key=lambda item: not any(symbol in watched for symbol, _, _ in item[1])):
        if not any(symbol in watched for symbol, _, _ in entries):
            break
        label = next((label.strip() for _, key, value in entries
                      if isinstance(label := value or known.get(key), str) and label.strip()), None)
        if not label:
            cache_key = "sector-profile:" + isin
            if attempts >= 6 or cache_key in recent:
                continue
            attempts += 1
            try:
                def get_sector():
                    try:
                        body = market.get(settings, f"/v2/fundamentals/{isin}/profile")
                    except MarketError as error:
                        if error.status in {400, 404, 422}:
                            return None
                        raise
                    sector = body.get("sector") if isinstance(body, dict) else None
                    return sector.strip()[:100] if isinstance(sector, str) and sector.strip() else None

                label = cached(store, cache_key, get_sector, 7 * 86400)
            except MarketError as error:
                if error.status in {401, 403, 409, 429, 503}:
                    warnings.append(str(error))
                    break
                warnings.append("A monitored instrument had no available Upstox profile.")
                continue
        fresh = {(key, label) for _, key, _ in entries if key not in known and label}
        if fresh:
            with store.connect() as conn:
                conn.executemany("INSERT OR IGNORE INTO instrument_sectors VALUES(?,?,NULL,CURRENT_TIMESTAMP)", fresh)
            classified += len(fresh)
    return {"classified": classified, "profile_requests": attempts, "data_warnings": sorted(set(warnings))}


def close_observation(symbol, instrument_key, first, second):
    if not isinstance(first, dict) or not isinstance(second, dict):
        return None
    prior, closing = first.get("close"), second.get("close")
    earlier, latest = first.get("time"), second.get("time")
    if (not all(type(value) in (int, float) and isfinite(value) and value > 0 for value in (prior, closing))
            or not all(type(value) in (int, float) and 0 < value < 4_100_000_000 for value in (earlier, latest))):
        return None
    first_day = datetime.fromtimestamp(earlier, IST).date()
    last_day = datetime.fromtimestamp(latest, IST).date()
    if last_day <= first_day:
        return None
    change = (closing / prior - 1) * 100
    if not isfinite(change):
        return None
    volume = second.get("volume")
    return {"symbol": symbol, "instrument_key": instrument_key, "trade_time": latest, "reference_date": last_day.isoformat(),
            "change_pct": change, "price": closing,
            "volume": volume if type(volume) is int and volume >= 0 else None}


def save_closed_sector_snapshot(store, market, settings, catalog, watched):
    from backend.research import market_phase

    with store.connect() as conn:
        known = dict(conn.execute("SELECT instrument_key,sector FROM instrument_sectors"))
    instruments = {catalog[symbol]["instrument_key"]: symbol for symbol in sorted(watched) if symbol in catalog
                   and (catalog[symbol].get("sector") or known.get(catalog[symbol]["instrument_key"]))}
    if not instruments:
        return 0
    instruments = dict(list(instruments.items())[:120])
    now = time()
    today = datetime.fromtimestamp(now, IST).date()
    previous_day = today - timedelta(days=1)
    try:
        timings = cached(store, f"sector-timings:{today}", lambda: market.get(settings, f"/v2/market/timings/{today}"), 900)
    except MarketError as error:
        if error.status in {401, 403, 429}:
            raise
        timings = None
    cutoffs = {venue: today if market_phase(timings if isinstance(timings, list) else None, venue, now)[1] else previous_day
               for venue in ("NSE", "BSE")}
    observations = {}

    def daily_bar(raw):
        if not isinstance(raw, dict) or type(raw.get("ts")) not in (int, float):
            return None
        return {**raw, "time": raw["ts"] / 1000}

    try:
        quotes = market.get(settings, "/v3/market-quote/ohlc", {"instrument_key": ",".join(instruments), "interval": "1d"})
    except MarketError as error:
        if error.status in {401, 403, 429}:
            raise
        quotes = None
    if isinstance(quotes, dict):
        for row in quotes.values():
            if not isinstance(row, dict):
                continue
            key = row.get("instrument_token")
            if not isinstance(key, str) or key not in instruments:
                continue
            observed = close_observation(instruments[key], key, daily_bar(row.get("prev_ohlc")), daily_bar(row.get("live_ohlc")))
            if observed and date.fromisoformat(observed["reference_date"]) <= cutoffs[key.split("_", 1)[0]]:
                observations[key] = observed
    # Upstox may send only the current daily bar. Read completed candles for a bounded subset in that case.
    missing = [key for key in instruments if key not in observations]
    for key in missing[:6]:
        cutoff = cutoffs[key.split("_", 1)[0]]
        try:
            bars = market.candles(settings, instruments[key], "1d", cutoff - timedelta(days=14), cutoff, store=store)
        except MarketError as error:
            if error.status in {401, 403, 429}:
                if not observations:
                    raise
                break
            continue
        bars = [bar for bar in bars if datetime.fromtimestamp(bar["time"], IST).date() <= cutoff]
        if len(bars) >= 2:
            observed = close_observation(instruments[key], key, bars[-2], bars[-1])
            if observed:
                observations[key] = observed
    if observations:
        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            prior = conn.execute("SELECT body FROM research_cache WHERE key=?", (SECTOR_SNAPSHOT,)).fetchone()
            rows = json.loads(prior[0]) if prior else {}
            for key, row in observations.items():
                if key not in rows or row["reference_date"] >= rows[key]["reference_date"]:
                    rows[key] = row
            rows = {key: row for key, row in rows.items()
                    if row["reference_date"] >= (today - timedelta(days=14)).isoformat()}
            conn.execute("""INSERT OR REPLACE INTO research_cache(key,expires,body)
                VALUES(?,unixepoch()+1209600,?)""", (SECTOR_SNAPSHOT, json.dumps(rows)))
    return len(observations)


def workstation_market_router(current_store, market, fixture_mode=lambda: False):
    router = APIRouter(prefix="/api")

    @router.get("/candles/cache-stats")
    def candles_cache_stats(request: Request):
        localhost_settings(request)
        return cache_stats(current_store())

    @router.get("/candles/{symbol}/markers")
    def markers(symbol: str, request: Request):
        localhost_settings(request)
        symbol = symbol.strip().upper()
        if not UNIVERSE_SYMBOL.fullmatch(symbol):
            raise HTTPException(422, "Use an eligible cash-equity symbol")
        with market.lock:
            key = market.catalog.get(symbol, {}).get("instrument_key", "")
        with current_store().connect() as conn:
            return chart_markers(conn, symbol, key.partition("|")[2] or None)

    @router.post("/candles/{symbol}/markers/refresh")
    def refresh_markers(symbol: str, request: Request):
        localhost_settings(request)
        symbol = symbol.strip().upper()
        if not UNIVERSE_SYMBOL.fullmatch(symbol):
            raise HTTPException(422, "Choose an eligible cash-equity instrument")
        store = current_store()
        policy = intelligence_preferences(store)
        if not policy.enabled or "upstox_actions" not in policy.providers or "announcement" not in policy.categories:
            raise HTTPException(409, "Enable Upstox corporate actions in Corporate Intelligence settings")
        config = load_settings(store).model_copy(update={"enabled": True})
        key = market.symbol_key(config, symbol)
        isin = key.partition("|")[2]
        if not re.fullmatch(r"IN[A-Z0-9]{10}", isin):
            raise HTTPException(422, "Corporate actions require a company ISIN")
        data = cached(store, "chart-actions:" + isin, lambda: market.get(config, f"/v2/fundamentals/{isin}/corporate-actions"), 3600)
        if not isinstance(data, list):
            raise HTTPException(502, "Unexpected Upstox corporate action data")
        for item in action_items(data, canonical_symbol(symbol), isin, now=int(time())):
            ingest(store, item)
        with store.connect() as conn:
            return chart_markers(conn, symbol, isin)

    @router.post("/scanner/sector-summary/refresh")
    def classify(request: Request):
        localhost_settings(request)
        if fixture_mode():
            raise HTTPException(409, "Sector coverage requires an Upstox market-data connection")
        store = current_store()
        settings = load_settings(store).model_copy(update={"enabled": True})
        market.token(settings)
        catalog, watched = heatmap_universe(market, settings)
        result = refresh_sector_profiles(store, market, settings, catalog, watched)
        try:
            result["completed_quotes"] = save_closed_sector_snapshot(store, market, settings, catalog, watched)
        except MarketError as error:
            result["completed_quotes"] = 0
            result["data_warnings"].append(str(error))
        if not result["completed_quotes"] and not result["data_warnings"]:
            result["data_warnings"].append("Upstox returned no comparable completed closes for the classified listings.")
        return result

    @router.get("/scanner/sector-summary")
    def sectors(request: Request):
        localhost_settings(request)
        now = int(time())
        with market.lock:
            catalog = {symbol: (item.get("instrument_key"), item.get("sector")) for symbol, item in market.catalog.items()}
            open_segments = {key for key in ("NSE_EQ", "BSE_EQ") if market.segments.get(key) == "NORMAL_OPEN"}
        quotes = market.quote_snapshot()[0]
        store = current_store()
        with store.connect() as conn:
            persisted = dict(conn.execute("SELECT instrument_key,sector FROM instrument_sectors"))
            day = conn.execute("""SELECT s.trading_day FROM trading_sessions s JOIN market_observations m ON m.session_id=s.id
                                  WHERE m.quote IS NOT NULL ORDER BY s.trading_day DESC LIMIT 1""").fetchone()
            cached = [] if not day else conn.execute("""SELECT m.symbol,m.quote,m.retrieved FROM market_observations m
                JOIN trading_sessions s ON s.id=m.session_id WHERE s.trading_day=? AND m.quote IS NOT NULL
                ORDER BY m.retrieved,m.session_id""", (day[0],)).fetchall()
            snapshot = conn.execute("SELECT body FROM research_cache WHERE key=? AND expires>?",
                                    (SECTOR_SNAPSHOT, now)).fetchone()

        def classification(symbol, quote):
            key, label = catalog.get(symbol, (None, None))
            return persisted.get(quote.get("instrument_key")) or label or persisted.get(key)

        observations = {}
        observed = None
        for row in cached:
            quote = json.loads(row["quote"])
            venue = "BSE_EQ" if row["symbol"].startswith("BSE:") else "NSE_EQ"
            if not open_segments or venue in open_segments and quote.get("trade_time", 0) >= now - 300 and row["retrieved"] >= now - 300:
                observations[row["symbol"]] = quote
                observed = row["retrieved"]
        if open_segments:
            for symbol, quote in quotes.items():
                if quote.get("source") == "LIVE" and quote.get("segment") in open_segments and symbol not in observations:
                    observations[symbol] = quote
                    observed = max(observed or 0, quote.get("received_at", now))
        rows = sector_rows([(symbol, classification(symbol, quote), quote) for symbol, quote in observations.items()], observed)
        source = "UNAVAILABLE" if not rows else "LIVE" if open_segments else "LAST_SESSION"
        reference = datetime.fromtimestamp(observed, IST).date().isoformat() if observed else None
        if source != "LIVE" and snapshot:
            dated = [(quote["symbol"], classification(quote["symbol"], quote), quote) for quote in json.loads(snapshot[0]).values()]
            latest = max((quote["reference_date"] for _, sector, quote in dated if sector), default=None)
            if latest and (source == "UNAVAILABLE" or latest >= reference):
                observations = {symbol: quote for symbol, _, quote in dated if quote["reference_date"] == latest}
                rows = sector_rows([(symbol, classification(symbol, quote), quote) for symbol, quote in observations.items()], None)
                source, reference, observed = "COMPLETED_CLOSE", latest, None
        warnings = []
        if not rows:
            warnings.append("No sector snapshots yet. Refresh sector data to load verified closes and sector labels from Upstox.")
        return {"rows": rows, "source": source, "can_auto_refresh": not fixture_mode() and load_settings(store).enabled,
                "observed_at": observed, "reference_date": reference,
                "unclassified": sum(classification(symbol, quote) is None for symbol, quote in observations.items()),
                "data_warnings": warnings}

    return router
