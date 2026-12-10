"""Evidence-based cash-equity setup review for the existing scanner and terminal."""

from datetime import datetime, time as daytime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from backend.lifecycle import IST, UNIVERSE_SYMBOL, paise
from backend.upstox import MarketError, load_settings
from backend.upstox_routes import localhost_settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS instrument_sectors (
    instrument_key TEXT PRIMARY KEY, sector TEXT NOT NULL, industry TEXT, updated_at TEXT NOT NULL
);
"""


class SetupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    symbol: str = Field(min_length=1, max_length=54)
    exchange: Literal["NSE", "BSE"]
    entry_price: int = Field(gt=0, le=100_000_000)
    side: Literal["BUY", "SELL"] = "BUY"


def completed_weeks(bars, now):
    weekly = {}
    for row in bars:
        observed = datetime.fromtimestamp(row["time"], IST)
        key = observed.isocalendar()[:2]
        if key < now.isocalendar()[:2]:
            weekly[key] = row
    return [weekly[key] for key in sorted(weekly)]


def rsi14(closes):
    if len(closes) < 15:
        return None
    changes = [right - left for left, right in zip(closes, closes[1:])]
    gain = sum(max(0, item) for item in changes[:14]) / Decimal(14)
    loss = sum(max(0, -item) for item in changes[:14]) / Decimal(14)
    for item in changes[14:]:
        gain = (gain * 13 + max(0, item)) / 14
        loss = (loss * 13 + max(0, -item)) / 14
    if not loss:
        return Decimal(100 if gain else 50)
    return (100 - 100 / (1 + gain / loss)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def opening_range(bars, now, entry_price, *, duration=15):
    """Use a contiguous regular opening range and post-range, completed five-minute closes."""
    start = datetime.combine(now.date(), daytime(9, 15), IST)
    start_epoch = int(start.timestamp())
    cutoff = start_epoch + duration * 60
    completed = {row["time"]: row for row in bars if start_epoch <= row["time"] and row["time"] + 300 <= now.timestamp()}
    expected = range(start_epoch, cutoff, 300)
    if any(stamp not in completed for stamp in expected):
        return {"state": "UNAVAILABLE", "reason": "The completed regular-session opening range has gaps or has not closed."}
    opening = [completed[stamp] for stamp in expected]
    upper = max(paise(row["high"]) for row in opening)
    lower = min(paise(row["low"]) for row in opening)
    following = [completed[stamp] for stamp in sorted(completed) if stamp >= cutoff]
    trigger = next((row for row in following if paise(row["close"]) > upper), None)
    latest = paise(following[-1]["close"]) if following else None
    state = "WAITING" if not trigger else "ABOVE_RANGE" if latest > upper else "BACK_INSIDE_RANGE"
    return {"state": state, "high_paise": upper, "low_paise": lower, "trigger_at": trigger["time"] if trigger else None,
            "entry_above_range": entry_price > upper, "last_completed_at": following[-1]["time"] if following else opening[-1]["time"]}


def score_setup(request, now, daily, nifty_daily, hourly, today_volume, sector_return, breadth, sell_type=None):
    conditions = []
    warnings = []
    if len(completed_weeks(daily, now)) < 20:
        warnings.append("At least 20 completed weekly bars are required.")
    if len(hourly) < 20:
        warnings.append("At least 20 completed hourly bars are required.")
    if len(daily) < 50 or len(nifty_daily) < 50:
        warnings.append("Stock and Nifty each require 50 completed daily bars.")
    insufficient = bool(warnings)

    def add(name, points, maximum, detail, available=True):
        conditions.append({"name": name, "passed": points > 0 if available else None, "points_awarded": points if available else None,
                           "max_points": maximum, "detail": detail, "data_available": available})
        if not available:
            warnings.append(f"{name}: {detail}")

    closing = sell_type == "close_long"
    for bars, name in ((nifty_daily, "Nifty 50 daily trend"), (daily, "Stock daily trend")):
        if len(bars) < 50:
            add(name, 0, 2, "50 completed daily bars unavailable", False)
        else:
            closes = [Decimal(str(row["close"])) for row in bars[-50:]]
            average = sum(closes) / 50
            add(name, 0 if closing else 2 if closes[-1] > average else -1, 2,
                "Trend is neutral for a long exit." if closing else f"Close ₹{closes[-1]:.2f}, SMA 50 ₹{average:.2f}")
    add("Sector trend", 0 if closing or sector_return is None else int(sector_return > 0), 1,
        "Sector performance is neutral for a long exit." if closing else "Verified sector coverage unavailable" if sector_return is None
        else f"Fresh observed sector average {sector_return:+.2f}%", closing or sector_return is not None)

    volumes = [row.get("volume") for row in daily[-20:]]
    if today_volume is None or len(volumes) < 20 or any(item is None for item in volumes) or not sum(volumes):
        add("Relative volume", 0, 2, "Observed intraday volume or 20 completed daily volumes unavailable", False)
    else:
        relative = Decimal(today_volume) * 20 / sum(volumes)
        add("Relative volume", 2 if relative > 2 else 1 if relative >= Decimal("1.5") else -1, 2,
            f"{relative:.2f}× observed intraday volume vs. 20 full sessions")
    clock = now.time()
    add("Time of day", 1 if daytime(9, 30) <= clock < daytime(11, 30) else -2 if clock >= daytime(14) else 0, 1,
        now.strftime("%H:%M:%S IST"))
    if closing:
        add("Market breadth", 0, 1, "Breadth is neutral for a long exit.")
    elif breadth is None:
        add("Market breadth", 0, 1, "Fewer than 50 fresh monitored cash-equity quotes", False)
    else:
        add("Market breadth", 1 if breadth > Decimal("55") else -1 if breadth < Decimal("45") else 0, 1,
            f"{breadth:.2f}% advancing among fresh observed equities")
    rsi = rsi14([Decimal(str(item["close"])) for item in daily])
    add("Daily RSI (14)", int(not closing and rsi is not None and 50 <= rsi <= 70), 1,
        f"{rsi:.2f}" if rsi is not None else "14 completed daily price changes unavailable", rsi is not None)
    score = None if insufficient else min(9, sum(item["points_awarded"] or 0 for item in conditions))
    verdict = "INSUFFICIENT_DATA" if score is None else "TRADE" if score >= 6 else "WAIT" if score >= 4 else "AVOID"
    return {"symbol": request.symbol, "exchange": request.exchange, "side": request.side, "sell_type": sell_type,
            "score": score, "max_score": 9, "verdict": verdict, "tradeable": score is not None and score >= 6,
            "insufficient_data": insufficient, "conditions": conditions, "data_warnings": warnings,
            "calculated_at": now.isoformat()}


def collect_setup(market, store, body, symbol, sell_type=None, include_opening_range=False, *, now=None):
    now = now or datetime.now(IST)
    today = now.date()
    config = load_settings(store).model_copy(update={"enabled": True})
    unavailable = []

    def candles(label, key, interval, start, end):
        try:
            return market.candles(config, key, interval, start, end, store=store)
        except MarketError as error:
            unavailable.append(f"{label}: {error}")
            return []

    daily = candles("Stock history", symbol, "1d", today - timedelta(days=180), today - timedelta(days=1))
    nifty = candles("Nifty history", "NIFTY 50", "1d", today - timedelta(days=100), today - timedelta(days=1))
    hours = candles("Hourly history", symbol, "1h", today - timedelta(days=16), today)
    hourly = [row for row in hours if row["time"] + 3600 <= now.timestamp()]
    current = [item for item in hourly if datetime.fromtimestamp(item["time"], IST).date() == today]
    quotes = market.quote_snapshot()[0]
    equities = [Decimal(str(item["change_pct"])) for item in quotes.values() if item.get("source") == "LIVE"
                and item.get("segment") in {"NSE_EQ", "BSE_EQ"} and item.get("change_pct") is not None]
    breadth = Decimal(sum(item > 0 for item in equities) * 100) / len(equities) if len(equities) >= 50 else None
    with market.lock:
        catalog = dict(market.catalog)
    listed = catalog.get(symbol, {})
    known_sectors = [(item["instrument_key"], item["sector"], item.get("industry"), now.isoformat()) for item in catalog.values()
                     if isinstance(item.get("sector"), str) and item["sector"].strip()]
    with store.connect() as conn:
        if known_sectors:
            conn.executemany("INSERT OR REPLACE INTO instrument_sectors VALUES(?,?,?,?)", known_sectors)
        sectors = dict(conn.execute("SELECT instrument_key,sector FROM instrument_sectors"))
    sector = sectors.get(listed.get("instrument_key"))
    sector_changes = [] if not sector else [Decimal(str(item["change_pct"])) for key, item in quotes.items()
        if item.get("source") == "LIVE" and item.get("change_pct") is not None and sectors.get(catalog.get(key, {}).get("instrument_key")) == sector]
    sector_return = sum(sector_changes) / len(sector_changes) if sector_changes else None
    result = score_setup(body, now, daily, nifty, hourly, sum(item["volume"] for item in current) if current else None,
                         sector_return, breadth, sell_type)
    result["data_warnings"].extend(unavailable)
    if include_opening_range:
        five_minute = candles("Opening range", symbol, "5m", today, today)
        result["opening_range"] = opening_range(five_minute, now, body.entry_price)
    return result


def setup_router(market, current_store):
    router = APIRouter(prefix="/api/scanner")

    @router.post("/setup-score")
    def setup_score(body: SetupRequest, request: Request, include_opening_range: bool = False):
        localhost_settings(request)
        base = body.symbol.upper()
        prefix, separator, name = base.partition(":")
        if separator and prefix != body.exchange:
            raise HTTPException(422, "The symbol and selected exchange do not match")
        base = name if separator else base
        symbol = base if body.exchange == "NSE" else "BSE:" + base
        if not UNIVERSE_SYMBOL.fullmatch(symbol):
            raise HTTPException(422, "Enter an eligible cash-equity symbol")
        body = body.model_copy(update={"symbol": base})
        store = current_store()
        with store.connect() as conn:
            held = conn.execute("SELECT quantity FROM positions WHERE symbol=?", (symbol,)).fetchone()
        if body.side == "SELL" and not held:
            raise HTTPException(409, "Short selling not enabled for this session")
        sell_type = "close_long" if body.side == "SELL" else None
        return collect_setup(market, store, body, symbol, sell_type, include_opening_range)

    return router
