"""Bounded official-source connectors and deterministic early-warning detectors."""

import asyncio
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from math import isfinite
from statistics import mean, median, stdev
from time import monotonic, time
import json
import re
from urllib.parse import quote, urljoin, urlsplit
from xml.etree import ElementTree

from fastapi.concurrency import run_in_threadpool
import httpx2

from backend.intelligence import ALERT_FLOOR, SUSPECT, Evidence, ingest, preferences, public_url
from backend.upstox import API, IST, MarketError, load_settings

FEEDS = {
    "pib": "https://www.pib.gov.in/RssMain.aspx?ModId=6&Lang=1&Regid=1&reg=1",
    "fed": "https://www.federalreserve.gov/feeds/press_all.xml",
}
SEC_ISSUERS = {"INFY": "0001067491", "WIPRO": "0001123799"}
TRADE_INDICATORS = {"NE.EXP.GNFS.CD": "exports", "NE.IMP.GNFS.CD": "imports"}
CLASSIFIERS = [
    ("rating", r"credit rating|rating downgrade|rating upgrade|rating outlook"),
    ("contracts", r"awards? (?:a |the )?contract|contract award(?:ed|s)?|letter of award"),
    ("governance", r"auditor resign|regulatory action|sebi order|enforcement action"),
    ("distress", r"insolven|debt default|misses? payment|bankruptcy"),
    ("promoter", r"promoter pledg|pledged shares"),
    ("results", r"quarterly results|financial results|quarterly earnings"),
    ("expansion", r"capacity expansion|raises guidance|cuts guidance|commissions? .*plant|business expansion"),
    ("patent", r"patent granted|regulatory approval|receives approval"),
    ("sector", r"sector policy|sector-wide|industry policy|industry-wide"),
]


def classify(title, default):
    return next((group for group, pattern in CLASSIFIERS if re.search(pattern, title, re.I)), default)


def angle(title):
    if re.search(r"\b(downgrad\w*|default\w*|resign\w*|insolven\w*|cuts guidance|cancel\w*)\b", title, re.I):
        return "negative", None, "Review the reported adverse change and its financial implications."
    if re.search(r"\b(upgrad\w*|raises guidance|contract award|capacity expansion)\b", title, re.I):
        return "positive", "Possible improvement in business outlook; verify scale, timing and terms.", None
    return "neutral", None, None


def finite(value):
    return isinstance(value, (float, int)) and not isinstance(value, bool) and isfinite(value)


def iso_date(value):
    try:
        when = datetime.strptime(value, "%d %b %Y").replace(tzinfo=IST)
        return int(when.timestamp())
    except (ValueError, TypeError):
        return None


def _parse_effective_ts(value):
    """Parse an upstream effective/filing/event date into epoch seconds; returns None when absent or invalid."""
    if value is None or isinstance(value, bool):
        return None
    if finite(value):
        if value >= 1e12:
            return int(value // 1000)
        return int(value) if value > 0 else None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    parsed = iso_date(text)
    if parsed is not None:
        return parsed
    try:
        stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=IST)
        return int(stamp.timestamp())
    except (ValueError, TypeError, OverflowError):
        return None


def rss_items(data, source, symbols):
    from backend.news_sources import safe_xml  # ponytail: local import avoids a circular import at module load
    root = safe_xml(data)
    channel = root.find("channel")
    if channel is None:
        raise ValueError("Expected an RSS channel")
    for item in channel.findall("item")[:80]:
        title = (item.findtext("title") or "").strip()[:300]
        link = urljoin(FEEDS[source], (item.findtext("link") or "").strip())
        host = urlsplit(link).hostname
        domains = {"pib": {"pib.gov.in", "www.pib.gov.in"}, "fed": {"www.federalreserve.gov", "federalreserve.gov"}}
        if not title or host not in domains[source] or not public_url(link) or link == FEEDS[source]:
            continue
        try:
            stamp = parsedate_to_datetime(item.findtext("pubDate"))
            published = int(stamp.timestamp()) if stamp.tzinfo else None
        except (ValueError, TypeError, OverflowError):
            published = None
        category = classify(title, "macro")
        stance, positive, negative = angle(title)
        detected = []
        # The explicit full company name is a narrower match than a ticker in a government headline.
        for symbol, listing in symbols.items():
            name = str(listing.get("name", "")).upper().strip()
            stem = re.sub(r"\s+(?:LIMITED|LTD\.?)$", "", name).strip()
            if source == "pib" and len(stem) >= 8 and re.search(r"(?<!\w)" + re.escape(stem) + r"(?!\w)", title.upper()):
                detected.append(symbol)
        for symbol in detected or [""]:
            yield Evidence(symbol, category, title, source, source, FEEDS[source], link, original_url=link,
                           published_at=published, reliability="Official government feed",
                           stance=stance, positive=positive, negative=negative,
                           limitation="Headline classification. A release does not establish issuer exposure or contract economics.",
                           materiality=ALERT_FLOOR.get(category, 50))


def news_items(data, watch, *, now):
    if not isinstance(data, dict):
        raise ValueError("Unexpected Upstox news response")
    by_key = {item["instrument_key"]: symbol for symbol, item in watch.items()}
    for key, articles in data.items():
        if key not in by_key or not isinstance(articles, list):
            continue
        for article in articles[:35]:
            if not isinstance(article, dict):
                continue
            title = str(article.get("heading") or "").strip()[:300]
            link = public_url(article.get("article_link"))
            stamp = article.get("published_time")
            if not title or not finite(stamp) or stamp < 1e12 or int(stamp // 1000) > now + 300:
                continue
            published = int(stamp // 1000)
            if not link:
                continue
            category = classify(title, "news")
            stance, positive, negative = angle(title)
            effective = _parse_effective_ts(article.get("effective_time") or article.get("effective_at"))
            yield Evidence(by_key[key], category, title, "upstox_news", "upstox-newsroom", API + "/v2/news", link,
                           original_url=link, published_at=published, effective_at=effective,
                           reliability="Publisher report",
                           stance=stance, positive=positive, negative=negative,
                           materiality=ALERT_FLOOR.get(category, 55),
                           metrics={"independence": "secondary"},
                           limitation="Publisher headline only. Syndicated reports do not independently verify the underlying claim.",
                           issuer=key.partition("|")[2])


def action_items(data, symbol, isin, *, now):
    if not isinstance(data, list):
        raise ValueError("Unexpected Upstox corporate actions response")
    for item in data[:25]:
        if not isinstance(item, dict):
            continue
        fields = {str(part["name"]).lower(): part.get("value") for part in item.get("event_details", [])
                  if isinstance(part, dict) and "name" in part}
        at = iso_date(fields.get("announcement date"))
        effective = (iso_date(item.get("expiry_date"))
                     or _parse_effective_ts(fields.get("ex-date"))
                     or _parse_effective_ts(fields.get("record date"))
                     or _parse_effective_ts(fields.get("effective date")))
        if at is None and effective is None:
            continue
        name = str(item.get("name") or "Corporate action")[:60]
        title = f"{symbol} · {name}"
        anchor = f"{name.lower()}:{at}:{effective}"
        yield Evidence(symbol, "announcement", title,
                       "upstox_actions", "issuer:" + isin,
                       API + f"/v2/fundamentals/{isin}/corporate-actions", anchor,
                       published_at=at, effective_at=effective, anchor=anchor,
                       materiality=55 if name.lower() == "dividend" else 62, issuer=isin,
                       limitation="Source provides calendar dates only. Original exchange filing and time of publication were not supplied.",
                       metrics={"publication_precision": "date", "amount": item.get("amount"), "ratio": item.get("ratio")})


def fundamental_items(data, symbol, isin, settings, endpoint):
    if endpoint == "share-holdings" and not isinstance(data, list):
        raise ValueError("Unexpected Upstox shareholding response")
    if endpoint == "income-statement" and not isinstance(data, dict):
        raise ValueError("Unexpected Upstox income statement response")
    rows = data if endpoint == "share-holdings" else data.get("income_statement", [])
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        label = row.get("category")
        history = row.get("history", [])
        if (not isinstance(history, list) or len(history) < 2 or
                not all(isinstance(item, dict) and finite(item.get("value")) and item.get("period") for item in history[:2])):
            continue
        present, prior = history[:2]
        current, previous = present["value"], prior["value"]
        period = str(present["period"])[:20]
        effective = _parse_effective_ts(present.get("effective_date") or present.get("filing_date") or present.get("published_at"))
        anchor = f"{endpoint}:{label}:{period}"
        if endpoint == "share-holdings":
            if label not in {"fii", "other_dii", "mutual_funds", "promoters"}:
                continue
            delta = current - previous
            if abs(delta) < settings.ownership_delta_pp:
                continue
            yield Evidence(symbol, "promoter" if label == "promoters" else "institutional",
                           f"{symbol} · {label.replace('_', ' ').upper()} ownership moved {delta:+.2f} pp ({period})",
                           "upstox_fundamentals", "issuer:" + isin, API + f"/v2/fundamentals/{isin}/{endpoint}",
                           anchor, effective_at=effective, anchor=anchor, materiality=68, issuer=isin,
                           metrics={"period": period, "current_percent": current, "prior_percent": previous, "delta_pp": round(delta, 3)},
                           limitation="Reported ownership percentages, not individual trades or proof of accumulation. Filing timestamp unavailable.")
        elif label == "net_profit":
            result = Evidence(symbol, "results", f"{symbol} · reported quarterly net profit ({period})",
                              "upstox_fundamentals", "issuer:" + isin, API + f"/v2/fundamentals/{isin}/{endpoint}",
                              anchor, effective_at=effective, anchor=anchor, materiality=60, issuer=isin,
                              metrics={"period": period, "net_profit_crore": current, "prior_quarter_crore": previous},
                              limitation="Quarter labels are not publication timestamps. Compare seasonality before interpreting changes.")
            yield result
            # Compare the same quarter one year earlier to reduce seasonal false positives.
            year_ago = history[4] if len(history) >= 5 and isinstance(history[4], dict) else {}
            old = year_ago.get("value")
            match = re.fullmatch(r"([A-Za-z]{3}) (\d{4})", period)
            comparable = (match and year_ago.get("period") == f"{match[1]} {int(match[2]) - 1}" and finite(old))
            if comparable and old > 0 and 100 * (old - current) / old >= settings.distress_drop_pct:
                drop = round(100 * (old - current) / old, 2)
                yield Evidence(symbol, "distress", f"{symbol} · quarterly net profit fell {drop:.1f}% year over year",
                               "upstox_fundamentals", "issuer:" + isin, API + f"/v2/fundamentals/{isin}/{endpoint}",
                               anchor + ":warning", effective_at=effective, anchor=anchor + ":warning", materiality=80, issuer=isin,
                               stance="negative", negative="Reported profitability deteriorated on a comparable-quarter basis.",
                               metrics={"period": period, "current_crore": current, "year_ago_crore": old, "decline_pct": drop},
                               limitation="Profit decline is a screening signal, not a solvency or liquidity finding. Filing time unavailable.")


def market_items(bars, symbol, key, settings, *, now):
    completed = [item for item in bars if item["time"] + 300 <= now]
    if len(completed) < 21:
        return
    sample = completed[-21:]
    if any(right["time"] - left["time"] != 300 for left, right in zip(sample, sample[1:])):
        return
    recent = sample[-1]
    at = recent["time"] + 300
    if now - at > 600 or any(not finite(item["close"]) or item["close"] <= 0 or
                             not finite(item["volume"]) or item["volume"] < 0 for item in sample):
        return
    changes = [100 * (right["close"] / left["close"] - 1) for left, right in zip(sample, sample[1:])]
    baseline = median(item["volume"] for item in sample[:-1])
    ratio = recent["volume"] / baseline if baseline > 0 else 0
    sd = stdev(changes[:-1])
    z = (changes[-1] - mean(changes[:-1])) / sd if sd > .00001 else None
    origin = "exchange:" + key.partition("|")[0]
    path = API + "/v3/historical-candle/intraday/" + quote(key, safe="") + "/minutes/5"
    signal = []
    if ratio >= settings.volume_threshold:
        signal.append(("volume", f"completed bar volume {ratio:.2f}× trailing median", 70, "neutral"))
    if z is not None and abs(z) >= settings.price_z_threshold:
        signal.append(("price", f"completed bar return {changes[-1]:+.2f}% (z={z:+.1f})", 72, "neutral"))
    if ratio >= settings.volume_threshold and z is not None and abs(z) >= settings.price_z_threshold and (
            all(change > 0 for change in changes[-3:]) or all(change < 0 for change in changes[-3:])):
        signal.append(("accumulation", "potential " + ("accumulation" if z > 0 else "distribution") + " price-volume pattern", 75, "neutral"))
    for category, text, score, stance in signal:
        anchor = f"{category}:{at}"
        yield Evidence(symbol, category, f"{symbol} · {text}", "upstox_market", origin, path,
                       anchor, anchor=anchor, published_at=at, materiality=score, stance=stance,
                       reliability="Derived from completed Upstox bars",
                       metrics={"relative_volume": round(ratio, 3), "return_pct": round(changes[-1], 4),
                                "z_score": round(z, 3) if z is not None else None},
                       limitation="Short rolling intraday baseline. No participant identity, order flow, or unlawful activity is inferred.")


def sec_items(data, symbol):
    if not isinstance(data, dict) or str(data.get("cik")).zfill(10) != SEC_ISSUERS[symbol]:
        raise ValueError("SEC response issuer does not match the selected CIK")
    cik = SEC_ISSUERS[symbol]
    recent = data.get("filings", {}).get("recent", {})
    form_categories = {"3": "insider", "4": "insider", "5": "insider", "SCHEDULE 13D": "institutional",
                       "SCHEDULE 13G": "institutional", "6-K": "announcement", "20-F": "results", "10-Q": "results"}
    for form, accession, accepted, filed in list(zip(*(recent.get(key) or [] for key in (
            "form", "accessionNumber", "acceptanceDateTime", "filingDate"))))[:45]:
        category = form_categories.get(str(form).removesuffix("/A"))
        if not category or not re.fullmatch(r"\d{10}-\d{2}-\d{6}", str(accession)):
            continue
        try:
            stamp = datetime.fromisoformat(accepted)
            timestamp = int(stamp.timestamp()) if stamp.tzinfo else None
        except (ValueError, TypeError):
            timestamp = None
        link = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/{accession}-index.htm"
        effective = _parse_effective_ts(filed)
        yield Evidence(symbol, category, f"{symbol} · SEC Form {form} filed {str(filed)[:10]}", "sec", "sec-edgar",
                       f"https://data.sec.gov/submissions/CIK{cik}.json", accession, original_url=link,
                       published_at=timestamp, effective_at=effective, anchor=accession, materiality=64,
                       reliability="Official regulator filing metadata",
                       limitation="EDGAR acceptance time only. Form metadata does not establish trade direction, size, or first global publication.")


def trade_items(data, code, url):
    if not isinstance(data, list) or len(data) != 2 or not isinstance(data[1], list):
        raise ValueError("Invalid World Bank indicator response")
    records = [item for item in data[1] if isinstance(item, dict) and item.get("countryiso3code") == "IND"
               and finite(item.get("value")) and re.fullmatch(r"\d{4}", str(item.get("date")))]
    for item in records[:5]:
        year = item["date"]
        identifier = f"{code}:{year}:{item['value']}"
        yield Evidence("", "trade", f"India · annual {TRADE_INDICATORS[code]} of goods and services ({year})",
                       "world_bank", "world-bank-wdi", url, identifier, anchor=f"{code}:{year}",
                       original_url="https://data.worldbank.org/indicator/" + code, materiality=40,
                       reliability="World Bank World Development Indicators · CC BY 4.0",
                       limitation="Annual aggregate, subject to revisions. Reporting year is not a publication date.",
                       metrics={"reporting_year": year, "current_usd": item["value"]})


def download(url, contact=None):
    headers = {"User-Agent": "NexusPro public corporate intelligence" + (f" {contact}" if contact else ""),
               "Accept": "application/rss+xml, application/xml, application/json"}
    with httpx2.Client(timeout=7, trust_env=False, follow_redirects=False) as client:
        with client.stream("GET", url, headers=headers) as response:
            if response.status_code != 200:
                raise MarketError(f"Public source returned HTTP {response.status_code}")
            buffer = bytearray()
            for chunk in response.iter_bytes():
                buffer.extend(chunk)
                if len(buffer) > 4_000_000:
                    raise ValueError("Public response exceeded the local size limit")
    return bytes(buffer)


class IntelligenceWorker:
    def __init__(self, market, fetch=download):
        self.market = market
        self.fetch = fetch
        self.run_lock = asyncio.Lock()
        self.market_lock = asyncio.Lock()
        self.next_refresh = None
        self.cursor = 0
        self.market_cursor = 0
        self.error = None

    def status(self, store, source, state, count=0, error=None):
        with store.connect() as conn:
            conn.execute("INSERT OR REPLACE INTO intel_source_status VALUES (?,?,?,?,?)",
                         (source, state, int(time()), count, error))

    async def dispatch(self, store, selected, source, load):
        if source not in selected.providers:
            self.status(store, source, "DISABLED")
            return
        try:
            records = await run_in_threadpool(load)
            saved = await run_in_threadpool(self.persist, store, selected, records)
            self.status(store, source, "OK", saved)
        except Exception as error:
            self.status(store, source, "ERROR", error=str(error) if isinstance(error, MarketError) else type(error).__name__)

    async def news(self, store):
        from backend import news_worker  # lazy: news_classify imports this module
        fetch, now = news_worker.bytes_fetch(self.fetch), int(time())
        try:
            result = await run_in_threadpool(news_worker.run_cycle, store, self.market, fetch, now=now)
            await run_in_threadpool(news_worker.review_cycle, store, fetch, now, market=self.market)
        except Exception as error:
            self.status(store, "news", "ERROR", error=type(error).__name__)
            return
        for source, counts in result["sources"].items():  # one status row per enabled news source; none when all disabled
            self.status(store, source, "ERROR" if counts["error"] else "OK", counts["new"], counts["error"])

    @staticmethod
    def persist(store, selected, records):
        # D4: Upstox news is media, so a rumour word tags the item instead of creating an issuer hold (holds block BUY at the gate)
        media = lambda row: row.source == "upstox_news"
        return sum(bool(ingest(store, row, suspect_hold=not media(row))) for row in records
                   if row.category in selected.categories or (SUSPECT.search(row.title) and not media(row)))

    def bursts(self, store, selected, now):
        if "announcement" not in selected.categories:
            return
        with store.connect() as conn:
            rows = conn.execute(
                """SELECT e.symbol,COUNT(DISTINCT e.id) AS total,MAX(p.published_at) AS latest
                   FROM intel_events e JOIN intel_evidence p ON e.id=p.event_id
                   WHERE e.category='announcement' AND e.symbol<>'' AND p.source='sec'
                   AND p.published_at BETWEEN ? AND ? GROUP BY e.symbol HAVING COUNT(DISTINCT e.id)>=3""",
                (now - 86400, now)).fetchall()
        for row in rows:
            anchor = f"sec-filing-burst:{row['latest']}"
            ingest(store, Evidence(row["symbol"], "announcement", f"{row['symbol']} · {row['total']} SEC filings in 24h",
                                   "sec", "sec-edgar", "https://data.sec.gov/submissions/CIK" + SEC_ISSUERS[row["symbol"]] + ".json",
                                   anchor, published_at=row["latest"], anchor=anchor, materiality=70,
                                   reliability="Derived from official filing metadata",
                                   limitation="Filing frequency signal only. An active filing day can include routine disclosures."))

    async def refresh(self, store):
        async with self.run_lock:
            selected = preferences(store)
            if not selected.enabled:
                return
            with self.market.lock:
                watch = ({symbol: dict(self.market.catalog[symbol]) for symbol in selected.symbols if symbol in self.market.catalog}
                         if selected.symbols else {symbol: dict(row) for symbol, row in list(self.market.instruments.items())[:20]})
            for source, url in FEEDS.items():
                await self.dispatch(store, selected, source, lambda: list(rss_items(self.fetch(url), source, watch)))
            if "sec" in selected.providers:
                await self.dispatch(store, selected, "sec", lambda: [
                    item for symbol in selected.symbols if symbol in SEC_ISSUERS
                    for item in sec_items(json.loads(self.fetch(f"https://data.sec.gov/submissions/CIK{SEC_ISSUERS[symbol]}.json",
                                                               selected.sec_contact)), symbol)
                ])
                self.bursts(store, selected, int(time()))
            def world_bank():
                result = []
                for code in TRADE_INDICATORS:
                    url = f"https://api.worldbank.org/v2/country/IND/indicator/{code}?format=json&per_page=5"
                    result.extend(trade_items(json.loads(self.fetch(url)), code, url))
                return result
            await self.dispatch(store, selected, "world_bank", world_bank)
            await self.news(store)
            config = load_settings(store)
            enabled = [key for key in selected.providers if key.startswith("upstox_") and key != "upstox_market"]
            if not enabled:
                return
            if not watch or not config.enabled:
                for source in enabled:
                    self.status(store, source, "WAITING_FOR_UPSTOX")
                return
            now = int(time())
            items = list(watch.items())
            start = self.cursor % len(items)
            batch = (items + items)[start:start + min(5, len(items))]
            self.cursor += len(batch)
            def load_news():
                data = self.market.get(config, "/v2/news", {"category": "instrument_keys",
                                       "instrument_keys": ",".join(item["instrument_key"] for item in watch.values()),
                                       "page_number": 1, "page_size": 30})
                return list(news_items(data, watch, now=now))

            def company(group):
                collected = []
                for symbol, row in batch:
                    isin = row["instrument_key"].partition("|")[2]
                    if not re.fullmatch("IN[A-Z0-9]{10}", isin):
                        continue
                    for end in group:
                        params = {"type": "consolidated", "time_period": "quarterly", "fs": "false"} if end == "income-statement" else None
                        data = self.market.get(config, f"/v2/fundamentals/{isin}/{end}", params)
                        if end == "corporate-actions":
                            collected.extend(action_items(data, symbol, isin, now=now))
                        else:
                            collected.extend(fundamental_items(data, symbol, isin, selected, end))
                return collected

            await self.dispatch(store, selected, "upstox_news", load_news)
            await self.dispatch(store, selected, "upstox_actions", lambda: company(("corporate-actions",)))
            await self.dispatch(store, selected, "upstox_fundamentals", lambda: company(("income-statement", "share-holdings")))

    async def refresh_market(self, store, selected):
        async with self.market_lock:
            if not selected.enabled or "upstox_market" not in selected.providers:
                return
            config = load_settings(store)
            quotes, _ = self.market.quote_snapshot()
            with self.market.lock:
                eligible = [(symbol, self.market.instruments[symbol]["instrument_key"])
                            for symbol in (selected.symbols or self.market.instruments) if symbol in self.market.instruments and
                            quotes.get(symbol, {}).get("source") == "LIVE"]
            if not eligible or not config.enabled:
                self.status(store, "upstox_market", "WAITING_FOR_FRESH_QUOTES")
                return
            start = self.market_cursor % len(eligible)
            batch = (eligible + eligible)[start:start + min(len(eligible), 10)]
            self.market_cursor += len(batch)
            now = int(time())
            await self.dispatch(store, selected, "upstox_market", lambda: [
                warning for symbol, key in batch
                for warning in market_items(self.market.candles(config, symbol, "5m"), symbol, key, selected, now=now)
            ])

    async def run_market(self, store, shutdown):
        last_run = float("-inf")
        while not shutdown.is_set():
            try:
                config = preferences(store)
                enabled = config.enabled and store.setting("shutdown_prepared") != "true"
                if enabled and monotonic() - last_run >= config.market_interval_minutes * 60:
                    last_run = monotonic()
                    await self.refresh_market(store, config)
                elif not enabled:
                    last_run = float("-inf")
            except Exception as error:
                self.status(store, "upstox_market", "ERROR", error=type(error).__name__)
            try:
                await asyncio.wait_for(shutdown.wait(), timeout=5)
            except TimeoutError:
                pass

    async def run(self, store, shutdown):
        last_run = float("-inf")
        while not shutdown.is_set():
            try:
                config = preferences(store)
                duration = config.interval_minutes * 60
                with store.connect() as conn:
                    researching = conn.execute("SELECT 1 FROM research_runs WHERE state='RUNNING' AND expires>unixepoch()").fetchone()
                enabled = config.enabled and (store.setting("shutdown_prepared") != "true" or bool(researching))
                if enabled and monotonic() - last_run >= duration:
                    last_run = monotonic()
                    self.next_refresh = int(time()) + duration
                    await self.refresh(store)
                    self.error = None
                elif not enabled:
                    last_run = float("-inf")
                    self.next_refresh = None
            except Exception as error:
                self.error = type(error).__name__
            try:
                await asyncio.wait_for(shutdown.wait(), timeout=5)
            except TimeoutError:
                pass
