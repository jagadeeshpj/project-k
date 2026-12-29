"""Upstox market-data transport. The only authenticated HTTP method is GET."""

import asyncio
import base64
import binascii
from collections import deque
from concurrent.futures import Future
from contextlib import nullcontext
import ctypes
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from functools import partial
import gzip
from hashlib import sha256
from io import BytesIO
import json
import logging
import math
import os
import re
from threading import RLock
from random import uniform
from time import monotonic, perf_counter_ns, time
from urllib.parse import quote, urlsplit
from uuid import uuid4

from fastapi.concurrency import run_in_threadpool
from google.protobuf.message import DecodeError
import httpx2
from pydantic import BaseModel, ConfigDict, Field
from typing import Literal
from websockets.asyncio.client import connect

from backend.core import utcnow
from backend.upstox_secret import WindowsTokenStore
from backend.upstox_wire import FeedResponse

_FEED_FROM_STRING = FeedResponse.FromString

API = "https://api.upstox.com"
ASSET_ROOT = "https://assets.upstox.com/market-quote/instruments/exchange/"
INDEX_KEYS = {"NIFTY 50": "NSE_INDEX|Nifty 50", "SENSEX": "BSE_INDEX|SENSEX",
              "BANK NIFTY": "NSE_INDEX|Nifty Bank", "INDIA VIX": "NSE_INDEX|India VIX"}
IST = timezone(timedelta(hours=5, minutes=30))
STALE_SECONDS = 60
MARKET_STATUS = {0: "PRE_OPEN_START", 1: "PRE_OPEN_END", 2: "NORMAL_OPEN",
                 3: "NORMAL_CLOSE", 4: "CLOSING_START", 5: "CLOSING_END"}
CHART_PERIODS = {"5D": (12, None), "1M": (31, "1d"), "3M": (92, "1d"), "6M": (183, "1d"),
                 "1Y": (366, "1d"), "3Y": (1096, "1w"), "5Y": (1827, "1w"), "MAX": (None, "1mo"),
                 "2D": (10, None), "7D": (7, None), "YTD": (None, "1d")}
EQUITY_SERIES = {"NSE": {"EQ", "BE", "BZ", "SM", "ST"},
                 "BSE": {"EQ", "A", "B", "X", "XT", "T", "M", "MT", "MS", "Z", "ZP", "P", "TS"}}
REGULAR_SERIES = {"NSE": {"EQ"}, "BSE": {"EQ", "A", "B", "X"}}
DEFAULT_TICK_SIZE = 0.05
DEFAULT_TICK_PAISE = 5
_MAX_TICK_PAISE = 10_000  # ₹100.00 upper sanity bound for cash-equity ticks


def _tick_to_paise(tick_size: float | int | Decimal = DEFAULT_TICK_SIZE) -> int:
    """Convert a rupee tick size (e.g. 0.05, 0.01, 0.10, 1.0) to exact integer paise."""
    if isinstance(tick_size, bool):
        raise ValueError("tick_size must be a positive number")
    try:
        dec = Decimal(str(tick_size))
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError(f"Invalid tick_size: {tick_size!r}") from None
    if not dec.is_finite() or dec <= 0:
        raise ValueError(f"tick_size must be positive and finite, got {tick_size!r}")
    paise_dec = dec * 100
    if paise_dec != paise_dec.to_integral_value():
        raise ValueError(f"tick_size must align to whole paise, got {tick_size!r}")
    paise_val = int(paise_dec)
    if paise_val <= 0:
        raise ValueError(f"tick_size must be at least 0.01, got {tick_size!r}")
    return paise_val


def _format_paise(price_paise: int) -> str:
    return f"{price_paise // 100}.{price_paise % 100:02d}"


def normalize_tick_size(raw) -> tuple[float, bool]:
    """Normalize an instrument master tick_size value to rupees.

    Upstox BOD JSON masters encode tick_size in paise (e.g. 5.0 for ₹0.05, 1.0 for ₹0.01),
    while pre-normalized rows may pass rupees directly (e.g. 0.05, 0.01).
    Returns ``(tick_size_rupees, tick_size_defaulted)``.
    """
    if raw is None or isinstance(raw, bool):
        return DEFAULT_TICK_SIZE, True
    try:
        dec = Decimal(str(raw).strip()) if isinstance(raw, str) else Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError):
        return DEFAULT_TICK_SIZE, True
    if not dec.is_finite() or dec <= 0:
        return DEFAULT_TICK_SIZE, True
    if dec < 1:
        paise_dec = dec * 100
        if paise_dec != paise_dec.to_integral_value():
            return DEFAULT_TICK_SIZE, True
        tick_paise = int(paise_dec)
    else:
        if dec != dec.to_integral_value():
            return DEFAULT_TICK_SIZE, True
        tick_paise = int(dec)
    if not (1 <= tick_paise <= _MAX_TICK_PAISE):
        return DEFAULT_TICK_SIZE, True
    return float(Decimal(tick_paise) / Decimal(100)), False


def validate_price_tick(price_paise: int, tick_size: float = DEFAULT_TICK_SIZE) -> tuple[bool, str | None]:
    """Validate that an integer-paise price is a positive multiple of ``tick_size`` (rupees)."""
    if isinstance(price_paise, bool) or not isinstance(price_paise, int):
        return False, "Price must be an integer amount in paise"
    if price_paise <= 0:
        return False, "Price must be positive"
    try:
        tick_paise = _tick_to_paise(tick_size)
    except ValueError as exc:
        return False, str(exc)
    rem = price_paise % tick_paise
    if rem != 0:
        down = price_paise - rem
        up = down + tick_paise
        return (
            False,
            f"Price ₹{_format_paise(price_paise)} is not a multiple of tick size "
            f"₹{_format_paise(tick_paise)} (nearest valid: ₹{_format_paise(down)} or ₹{_format_paise(up)})",
        )
    return True, None


def round_to_tick(price_paise: int, tick_size: float = DEFAULT_TICK_SIZE, direction: str = "nearest") -> int:
    """Round an integer-paise price to the tick grid using pure integer arithmetic.

    ``direction``: ``"down"`` (floor, e.g. long stop), ``"up"`` (ceil, e.g. target),
    or ``"nearest"`` (half-up). Always returns ``int`` paise.
    """
    if isinstance(price_paise, bool) or not isinstance(price_paise, int):
        raise ValueError("price_paise must be an integer")
    if price_paise < 0:
        raise ValueError("price_paise must be non-negative")
    tick_paise = _tick_to_paise(tick_size)
    if direction not in ("down", "up", "nearest"):
        raise ValueError(f"Unsupported rounding direction: {direction!r}")
    rem = price_paise % tick_paise
    if rem == 0:
        return price_paise
    if direction == "down":
        return price_paise - rem
    if direction == "up":
        return price_paise + (tick_paise - rem)
    return price_paise + (tick_paise - rem) if rem * 2 >= tick_paise else price_paise - rem


READ_LIMITS = ((1, 50, 40), (60, 500, 400), (1800, 2000, 1600))
# Published free Standard limits. Local configuration may only reduce these ceilings.
FULL_QUOTES_PATH = "/v3/market-quote/quotes"
QUOTE_BATCH_LIMIT = 500
SCANNER_RATE_LIMIT_COOLDOWN_SECONDS = 60
LTPC_ONLY_LIMIT = 5_000
LTPC_MIXED_LIMIT = 2_000
FULL_MIXED_LIMIT = 1_500
WS_LOG = logging.getLogger("nexus.upstox.market_socket")
WS_LOG.addHandler(logging.NullHandler())
WS_LOG.propagate = False


class MarketError(Exception):
    def __init__(self, message: str, status: int = 503, retry_after=None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class MarketSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    auth_type: Literal["analytics", "oauth"] = "analytics"
    created: date | None = None
    expires: date | None = None
    static_ip_registered: bool = False
    enabled: bool = False
    universe_limit: int = Field(300, ge=5, le=4900)
    full_depth_limit: int = Field(40, ge=0, le=500)
    exchange: Literal["NSE", "BSE", "BOTH"] = "NSE"
    scan_batch_size: int = Field(250, ge=10, le=QUOTE_BATCH_LIMIT)
    scan_parallel_batches: int | None = Field(default=None, ge=1, le=6)
    tier_one_size: int = Field(300, ge=25, le=4900)
    scan_interval_seconds: int = Field(2, ge=2, le=60)
    rotate_subscriptions: bool = True


def resource_bounds() -> dict:
    """Measure CPU cores and available RAM to cap bulk-batch tier concurrency safely."""
    cpus = max(1, os.cpu_count() or 1)
    avail_mb = None
    if os.name == "nt":
        class _MemoryStatusEx(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]
        status = _MemoryStatusEx(dwLength=ctypes.sizeof(_MemoryStatusEx))
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            avail_mb = int(status.ullAvailPhys // (1024 * 1024))
    max_parallel = min(6, max(1, cpus // 2))
    if avail_mb is not None:
        if avail_mb < 1024:
            max_parallel = 1
        elif avail_mb < 2048:
            max_parallel = min(max_parallel, 2)
        elif avail_mb < 4096:
            max_parallel = min(max_parallel, 3)
    return {"cpu_count": cpus, "available_ram_mb": avail_mb, "max_parallel_batches": max_parallel}


def effective_parallel_batches(settings: MarketSettings) -> int:
    bounds = resource_bounds()
    requested = settings.scan_parallel_batches
    if requested is None:
        requested = min(3, max(1, settings.scan_batch_size // 150))
    return max(1, min(requested, bounds["max_parallel_batches"]))


def effective_stream_limits(settings: MarketSettings) -> tuple[int, int]:
    current = resource_bounds()
    memory = current["available_ram_mb"]
    total_limit = LTPC_MIXED_LIMIT if settings.full_depth_limit else LTPC_ONLY_LIMIT
    depth_limit = min(FULL_MIXED_LIMIT, settings.full_depth_limit, settings.tier_one_size, max(5, current["cpu_count"] * 32))
    if memory is not None:
        total_limit = min(total_limit, max(40, memory // 2))
        depth_limit = min(depth_limit, max(5, memory // 16))
    return min(settings.universe_limit, total_limit - len(INDEX_KEYS)), depth_limit


def load_settings(store) -> MarketSettings:
    with store.connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key='upstox_market'").fetchone()
    return MarketSettings.model_validate_json(row[0]) if row else MarketSettings()


def store_settings(store, value: MarketSettings, *, credential_replaced=False):
    with store.connect() as conn:
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('upstox_market',?)",
                     (value.model_dump_json(),))
        if credential_replaced:
            conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('upstox_account_generation',lower(hex(randomblob(16))))")
            conn.execute("DELETE FROM settings WHERE key='upstox_last_connection_test'")
            conn.execute("DELETE FROM broker_holdings_snapshots")
            conn.execute("DELETE FROM broker_holdings_sync")


def market_day() -> date:
    return datetime.now(IST).date()


_UDAPI_CODE = re.compile(r"^UDAPI[0-9]{1,12}\Z")


def jwt_expiry_claims(token: str | None) -> dict:
    """Extract only safe integer iat/exp claims from a 3-part JWT; never returns secrets or user claims."""
    try:
        segments = (token or "").split(".")
        if len(segments) != 3 or not all(segments) or len(segments[1]) > 4096:
            return {}
        body = json.loads(base64.urlsafe_b64decode(segments[1] + "=" * (-len(segments[1]) % 4)))
        if not isinstance(body, dict):
            return {}
        return {name: body[name] for name in ("iat", "exp") if type(body.get(name)) is int and 0 < body[name] < 4_102_444_800}
    except (ValueError, TypeError, AttributeError, binascii.Error):
        return {}


def _sanitized_error_code(raw: bytes) -> str | None:
    try:
        payload = json.loads(raw[:4096])
        if isinstance(payload, dict):
            for item in payload.get("errors") or ():
                if isinstance(item, dict):
                    code = str(item.get("errorCode") or "").strip().upper()
                    if _UDAPI_CODE.fullmatch(code):
                        return code
    except (ValueError, TypeError, UnicodeError):
        pass
    return None


def request_bytes(url, params=None, token=None, limit=16_000_000, *, transport=None):
    if os.environ.get("NEXUS_MARKET_MODE") == "fixture":  # fixture mode never performs network I/O
        raise MarketError("Upstox is unavailable in fixture mode")
    headers = {"Accept": "application/json"}
    if url == API + "/v3/user/get-funds-and-margin":
        headers["Api-Version"] = "3.0"
    if token:
        headers["Authorization"] = "Bearer " + token
    try:
        with (nullcontext(transport) if transport is not None else httpx2.Client(timeout=8, follow_redirects=False, trust_env=False)) as client:
            with client.stream("GET", url, params=params, headers=headers) as response:
                if response.status_code != 200:
                    status = response.status_code
                    messages = {400: "Upstox rejected the request parameters", 401: "Upstox rejected the credential",
                                403: "Upstox denied permission for this endpoint", 429: "Upstox rate limit reached"}
                    header = response.headers.get("Retry-After", "")
                    retry = None
                    try:
                        retry = int(header) if header.isdecimal() else int(parsedate_to_datetime(header).timestamp() - time())
                    except (ValueError, TypeError, OverflowError):
                        pass
                    err_body = bytearray()
                    for chunk in response.iter_bytes():
                        err_body.extend(chunk)
                        if len(err_body) >= 4096:
                            break
                    code = _sanitized_error_code(bytes(err_body))
                    msg = messages.get(status, f"Upstox returned HTTP {status}")
                    if code:
                        msg = f"{msg} ({code})"
                    raise MarketError(msg, status if status in (400, 401, 403, 429) else 502, retry)
                result = bytearray()
                for chunk in response.iter_bytes():
                    result.extend(chunk)
                    if len(result) > limit:
                        raise MarketError("Upstox response exceeded the local size limit", 502)
                return result
    except httpx2.HTTPError:
        raise MarketError("Could not reach Upstox", 502) from None


class UpstoxMarket:
    def __init__(self, token_store=None, fetch=request_bytes, socket=connect, *, scanner_rate_limit_cooldown_s: float | None = None):
        self.secrets = token_store or WindowsTokenStore()
        self._scanner_cooldown_s = scanner_rate_limit_cooldown_s
        self.transport = (httpx2.Client(timeout=8, follow_redirects=False, trust_env=False,
                                        limits=httpx2.Limits(max_connections=16, max_keepalive_connections=8))
                          if fetch is request_bytes else None)
        self.fetch = partial(fetch, transport=self.transport) if self.transport is not None else fetch
        self.socket = socket
        self.lock = RLock()
        self.task = None
        self.control = asyncio.Lock()
        self.enabled = False
        self.connection = "DISCONNECTED"
        self.quotes = {}
        self.rest_quotes = {}
        self._segment_cache = {}
        self.last_frame_ns = 0
        self.segments = {}
        self.tick_count = 0
        self.subscription_count = 0
        self.full_depth_count = 0
        self.reconnect_count = 0
        self.invalid_frames = 0
        self.last_rest_quote_at = None
        self.api_latency_ms = None
        self.api_latency_samples = deque(maxlen=100)
        self.credential_metadata = None
        self.last_tick = None
        self.last_frame_at = None
        self.last_gap_at = None
        self.duplicates = 0
        self.out_of_order = 0
        self.last_test = None
        self.errors = deque(maxlen=20)
        self.masters = {}
        self.master_fetched = {}
        self.candle_cache = {}
        self.candle_requests = {}
        self.instruments = {}
        self.catalog = {}
        self.subscribed = set()
        self.priority = ()
        self.discovery_priority = {}
        self.exploration = ()
        self.stream_reasons = {}
        self.subscription_changes = []
        self.user_focus = None
        self.catalog_days = {}
        self.subscription_updates = asyncio.Event()
        self.limited_until = 0
        self.scan_backoff_until = 0
        self.rate_limit_count = 0
        self.read_requests = deque()
        self.cash_calendar = None
        self.algo = None  # optional read-only second data route, attached lazily by the data layer
        self.store = None  # optional Store for best-effort completed 5m/1d bar persistence
        self.next_calendar_refresh = 0
        self.tick_listeners = []
        self.raw_tick_listeners = []

    def reserve_read(self, priority=False):
        now = monotonic()
        with self.lock:
            while self.read_requests and self.read_requests[0] <= now - READ_LIMITS[-1][0]:
                self.read_requests.popleft()
            if not priority:
                remote = max(self.limited_until, self.scan_backoff_until) - time()
                if remote > 0:
                    raise MarketError("Upstox rate-limit cooldown is active", 429, math.ceil(remote))
            cooldown = 0
            for window, maximum, ordinary in READ_LIMITS:
                limit = maximum if priority else ordinary
                if len(self.read_requests) >= limit:
                    cooldown = max(cooldown, self.read_requests[-limit] + window - now)
            if cooldown > 0:
                raise MarketError("Upstox read capacity is temporarily limited", 429, math.ceil(cooldown))
            self.read_requests.append(now)

    def record(self, operation, error):
        with self.lock:
            self.errors.appendleft({"time": utcnow(), "operation": operation, "message": str(error)})

    def status(self, settings: MarketSettings) -> dict:
        remaining = (settings.expires - market_day()).days if settings.expires else None
        claims = self.token_metadata() if not settings.created or not settings.expires else {}
        expires_at = claims.get("exp") if not settings.expires else None
        seconds = max(0, int(expires_at - time())) if expires_at else None
        soon_seconds = 2 * 3600 if settings.auth_type == "oauth" else 7 * 86400
        token_status = ("EXPIRED" if seconds == 0 or remaining is not None and remaining < 0 else
                        "EXPIRING_SOON" if (seconds is not None and seconds <= soon_seconds or remaining is not None and remaining <= 7) else
                        "VALID" if seconds is not None or remaining is not None else "UNKNOWN")
        with self.lock:
            latency = sorted(self.api_latency_samples)
            catalog_by_exchange = {}
            for row in self.catalog.values():
                segment = row.get("segment") if isinstance(row, dict) else None
                exchange = segment.split("_", 1)[0] if isinstance(segment, str) and segment else "UNKNOWN"
                catalog_by_exchange[exchange] = catalog_by_exchange.get(exchange, 0) + 1
            return {
                **settings.model_dump(mode="json"),
                "credential_saved": self.secrets.path.is_file(),
                "remaining_days": remaining,
                "token_status": token_status, "remaining_seconds": seconds,
                "issued_at": claims.get("iat"), "expires_at": expires_at,
                "market_data": "UPSTOX" if self.enabled else "DISCONNECTED",
                "websocket": self.connection,
                "tick_count": self.tick_count,
                "subscriptions": self.subscription_count,
                "full_depth_subscriptions": self.full_depth_count, "invalid_frames": self.invalid_frames,
                "reconnect_count": self.reconnect_count, "last_rest_quote_at": self.last_rest_quote_at,
                "catalog_size": len(self.catalog),
                "catalog_exchanges": sorted(self.catalog_days),
                "catalog_by_exchange": dict(sorted(catalog_by_exchange.items())),
                "rate_limit_count": self.rate_limit_count,
                "effective_parallel_batches": effective_parallel_batches(settings),
                "resource_bounds": resource_bounds(),
                "read_budget": [{"window_seconds": window, "used": sum(stamp > monotonic() - window for stamp in self.read_requests),
                                 "limit": maximum, "ordinary_limit": ordinary} for window, maximum, ordinary in READ_LIMITS],
                "retry_after_seconds": max(0, round(max(self.limited_until, self.scan_backoff_until) - time())),
                "scan_backoff_seconds": max(0, round(self.scan_backoff_until - time())),
                "api_latency_ms": self.api_latency_ms,
                "api_p50_ms": latency[(len(latency) * 50 - 1) // 100] if latency else None,
                "api_p95_ms": latency[(len(latency) * 95 - 1) // 100] if latency else None,
                "last_tick": self.last_tick,
                "feed_age_seconds": round(max(0, time() - self.last_tick), 1) if self.last_tick else None,
                "frame_age_seconds": round(max(0, time() - self.last_frame_at), 1) if self.last_frame_at else None,
                "last_gap_at": self.last_gap_at, "duplicates": self.duplicates, "out_of_order": self.out_of_order,
                "last_test": self.last_test,
                "segments": dict(self.segments),
                "errors": list(self.errors),
                "permissions": {"market_data": "DOCUMENTED_READ_ONLY", "static_ip_account_gate": settings.static_ip_registered,
                                "margin_calculator": False, "broker_execution": False},
            }

    def token_metadata(self):
        """Read local JWT expiry hints without returning any credential or other claims."""
        try:
            mtime = self.secrets.path.stat().st_mtime_ns
            with self.lock:
                cached = self.credential_metadata
            if cached and cached[0] == mtime:
                return cached[1]
            claims = jwt_expiry_claims(self.secrets.load())
            with self.lock:
                self.credential_metadata = (mtime, claims)
            return claims
        except (OSError, ValueError, TypeError, AttributeError, binascii.Error):
            return {}

    def token(self, settings: MarketSettings, *, allow_disconnected=False) -> str:
        if not (settings.enabled or allow_disconnected):
            raise MarketError("Upstox is disconnected")
        if settings.expires and settings.expires < market_day():
            raise MarketError("The saved credential has expired", 401)
        try:
            value = self.secrets.load()
        except (OSError, ValueError):
            raise MarketError("Windows could not unlock the saved credential") from None
        if not value:
            raise MarketError("Save a market-data credential in Upstox settings first")
        claims = jwt_expiry_claims(value)
        if claims.get("exp") and claims["exp"] <= time():
            raise MarketError("The saved credential has expired (JWT exp elapsed)", 401)
        return value

    def get(self, settings, path, params=None, *, allow_disconnected=False, priority=False):
        token = self.token(settings, allow_disconnected=allow_disconnected)
        self.reserve_read(priority)
        started = monotonic()
        try:
            content = self.fetch(API + path, params, token)
            payload = json.loads(content)
            if isinstance(payload, dict) and any(
                isinstance(item, dict) and str(item.get("errorCode") or "").strip().upper() == "UDAPI10005"
                for item in (payload.get("errors") or [])
            ):
                raise MarketError("Upstox rate limit reached (UDAPI10005)", 429)
            if not isinstance(payload, dict) or payload.get("status") != "success" or "data" not in payload:
                raise MarketError("Unexpected Upstox response", 502)
            if "/market-quote/" in path and payload["data"]:
                with self.lock:
                    self.last_rest_quote_at = time()
            return payload["data"]
        except (ValueError, UnicodeError):
            error = MarketError("Invalid Upstox JSON response", 502)
            self.record(path, error)
            raise error from None
        except MarketError as error:
            if error.status == 429 or "UDAPI10005" in str(error).upper():
                with self.lock:
                    self.rate_limit_count += 1
                    delay = error.retry_after or min(300, 5 * 2 ** min(self.rate_limit_count, 6))
                    now_ts = time()
                    self.limited_until = max(self.limited_until, now_ts + max(1, delay))
                    cooldown_s = (
                        SCANNER_RATE_LIMIT_COOLDOWN_SECONDS
                        if self._scanner_cooldown_s is None
                        else self._scanner_cooldown_s
                    )
                    self.scan_backoff_until = max(
                        self.scan_backoff_until,
                        now_ts + max(cooldown_s, delay),
                    )
            self.record(path, error)
            raise
        finally:
            with self.lock:
                self.api_latency_ms = round((monotonic() - started) * 1000)
                self.api_latency_samples.append(self.api_latency_ms)

    def test_connection(self, settings):
        data = self.get(settings, "/v3/market-quote/ltp", {"instrument_key": INDEX_KEYS["NIFTY 50"]},
                        allow_disconnected=True)
        if not isinstance(data, dict) or not data:
            raise MarketError("Upstox returned no quote for the connection test", 502)
        with self.lock:
            self.last_test = utcnow()
        return {"ok": True, "checked_at": self.last_test, "latency_ms": self.api_latency_ms}

    def refresh_calendar(self, store, settings):
        from backend.lifecycle import cached

        if time() < self.next_calendar_refresh:
            return
        self.next_calendar_refresh = time() + 600
        year = market_day().year
        rows = cached(store, f"upstox-cash-calendar:{year}", lambda: self.get(settings, "/v2/market/holidays"), 21600)
        if not isinstance(rows, list) or not rows:
            return
        overrides = {}
        for item in rows:
            try:
                day = date.fromisoformat(item["date"])
                closed = {venue: False for venue in item["closed_exchanges"] if venue in {"NSE", "BSE"}}
                opened = {record["exchange"]: True for record in item["open_exchanges"] if record["exchange"] in {"NSE", "BSE"}}
            except (KeyError, ValueError, TypeError):
                continue
            overrides[day] = {**closed, **opened}
        if overrides:
            with self.lock:
                self.cash_calendar = (year, overrides)
            self.next_calendar_refresh = time() + 21600

    def trading_dates(self, key, first, last):
        venue = key.partition("_")[0]
        with self.lock:
            calendar = self.cash_calendar
        if not calendar or venue not in {"NSE", "BSE"}:
            return None
        year, overrides = calendar
        days = []
        for offset in range((last - first).days + 1):
            day = first + timedelta(days=offset)
            if day.year != year or overrides.get(day, {}).get(venue, day.weekday() < 5):
                days.append(day)
        return days

    def master(self, exchange):
        if exchange not in {"NSE", "BSE", "SUSPENDED"}:
            raise MarketError("Instrument master supports NSE and BSE", 422)
        with self.lock:
            cached = self.masters.get(exchange)
            cached_at = self.master_fetched.get(exchange)
        if cached and cached[0] == market_day() and (cached_at is None or time() - cached_at < 900):
            return cached[1]
        try:
            filename = "suspended-instrument" if exchange == "SUSPENDED" else exchange
            content = self.fetch(ASSET_ROOT + filename + ".json.gz")
            if content[:2] == b"\x1f\x8b":
                with gzip.GzipFile(fileobj=BytesIO(content)) as stream:
                    content = stream.read(96_000_001)
                if len(content) > 96_000_000:
                    raise ValueError("instrument master exceeds size limit")
            items = json.loads(content)
            if not isinstance(items, list):
                raise ValueError("invalid master")
            rows = [row for row in items if isinstance(row, dict) and row.get("instrument_key")]
        except (ValueError, OSError, EOFError):
            raise MarketError("Invalid Upstox instrument master", 502) from None
        with self.lock:
            self.masters[exchange] = (market_day(), rows)
            self.master_fetched[exchange] = time()
        return rows

    def instrument_catalog(self, settings, *, all_exchanges=False):
        exchanges = ("NSE", "BSE") if all_exchanges or settings.exchange == "BOTH" else (settings.exchange,)
        if all_exchanges:
            suspended = self.master("SUSPENDED")
        else:
            with self.lock:
                suspended = self.masters.get("SUSPENDED", (None, []))[1]
        # Separate trading series can share the same exchange/ISIN key.
        def identity(row):
            return row["instrument_key"], row.get("instrument_type"), str(row.get("exchange_token", ""))

        suspended_keys = {identity(row) for row in suspended}
        candidates = {}
        seen_keys = {}
        for exchange in exchanges:
            for row in self.master(exchange):
                symbol = row.get("trading_symbol")
                key = row.get("instrument_key")
                series = row.get("instrument_type")
                if (row.get("segment") == exchange + "_EQ" and series in EQUITY_SERIES[exchange] and symbol
                        and isinstance(key, str) and key.startswith(exchange + "_EQ|")
                        and identity(row) not in suspended_keys
                        and str(row.get("security_status", row.get("status", ""))).upper() not in {"SUSPENDED", "DELISTED", "INACTIVE"}):
                    local = symbol if exchange == "NSE" else "BSE:" + symbol
                    tick_size, tick_size_defaulted = normalize_tick_size(row.get("tick_size"))
                    normalized = {
                        **row,
                        "tick_size": tick_size,
                        "tick_size_defaulted": tick_size_defaulted,
                        "autonomous_eligible": series in REGULAR_SERIES[exchange] and row.get("lot_size", 1) == 1,
                    }
                    older = seen_keys.get(key)
                    if older and candidates[older]["autonomous_eligible"]:
                        continue
                    if older and normalized["autonomous_eligible"] and older != local:
                        candidates.pop(older)
                    if older is None and local not in candidates or normalized["autonomous_eligible"]:
                        if local in candidates:
                            seen_keys.pop(candidates[local]["instrument_key"], None)
                        candidates[local] = normalized
                        seen_keys[key] = local
        with self.lock:
            self.catalog = {symbol: row for symbol, row in self.catalog.items()
                            if row["segment"].split("_", 1)[0] not in exchanges} | candidates
            self.catalog_days.update({exchange: market_day() for exchange in exchanges})
        return candidates

    def keys(self, settings) -> dict:
        candidates = self.instrument_catalog(settings)
        with self.lock:
            protected = self.priority
            discoveries = dict(self.discovery_priority)
            exploration = self.exploration
            focused = [self.user_focus[0]] if self.user_focus and self.user_focus[1] > time() else []
            priority = tuple(dict.fromkeys([*protected, *focused, *discoveries]))
        missing_exchanges = {"BSE" if symbol.startswith("BSE:") else "NSE" for symbol in priority if symbol not in candidates}
        for exchange in missing_exchanges - ({settings.exchange} if settings.exchange != "BOTH" else {"NSE", "BSE"}):
            self.instrument_catalog(settings.model_copy(update={"exchange": exchange}))
        with self.lock:
            candidates.update((symbol, self.catalog[symbol]) for symbol in priority if symbol in self.catalog)
        reasons = {symbol: "Position or active research priority" for symbol in protected}
        for symbol in focused:
            reasons.setdefault(symbol, "Selected workstation instrument")
        reasons.update({symbol: reason for symbol, reason in discoveries.items() if symbol not in reasons})
        protected_set = set(protected)
        critical = [symbol for symbol in priority if symbol in candidates and (
            symbol in protected_set or discoveries.get(symbol) in {"Open paper position", "Current opportunity review"}
        )]
        limit, _ = effective_stream_limits(settings)
        scout_capacity = max(1, limit // 4) if settings.rotate_subscriptions and exploration else 0
        ranked = list(dict.fromkeys([*critical, *priority]))
        stream = [symbol for symbol in ranked if symbol in candidates][:min(limit, max(len(critical), limit - scout_capacity))]
        existing = set(stream)
        day = market_day().isoformat()
        ordered = sorted(candidates, key=lambda symbol: sha256(f"{day}:{candidates[symbol]['instrument_key']}".encode()).digest())
        if settings.rotate_subscriptions:
            allowed = {symbol for symbol in exploration if symbol in candidates and symbol not in existing}
            new_rows = [symbol for symbol in exploration if symbol in allowed]
            for symbol in new_rows[:max(0, limit - len(stream))]:
                stream.append(symbol)
                existing.add(symbol)
                reasons[symbol] = "Rotating discovery allocation"
        stream.extend(symbol for symbol in ordered if symbol not in existing)
        selected = {symbol: candidates[symbol] for symbol in stream[:limit]}
        wanted = {symbol: row["instrument_key"] for symbol, row in selected.items()}
        if not wanted:
            raise MarketError("The instrument master has no matching cash equities", 502)
        with self.lock:
            self.instruments = selected
            self.stream_reasons = {symbol: reasons.get(symbol, "Catalog allocation") for symbol in selected}
        return {**wanted, **INDEX_KEYS}

    def symbol_key(self, settings, symbol):
        if symbol in INDEX_KEYS:
            return INDEX_KEYS[symbol]
        with self.lock:
            exchange = "BSE" if symbol.startswith("BSE:") else "NSE"
            row = self.catalog.get(symbol)
            if exchange not in self.catalog_days and not row:
                row = self.instruments.get(symbol)
            current_day = self.catalog_days.get(exchange, market_day())
        if row and current_day == market_day():
            return row["instrument_key"]
        row = self.instrument_catalog(settings.model_copy(update={"exchange": exchange})).get(symbol)
        if not row:
            raise MarketError("Instrument is unavailable in the eligible exchange catalog", 404)
        return row["instrument_key"]

    def authorize_socket(self, settings):
        data = self.get(settings, "/v3/feed/market-data-feed/authorize", priority=True)
        address = data.get("authorized_redirect_uri") if isinstance(data, dict) else None
        try:
            parsed = urlsplit(address or "")
            host = parsed.hostname or ""
            if (parsed.scheme == "wss" and host.endswith(".upstox.com") and not parsed.username
                    and not parsed.password and not parsed.fragment and parsed.port in (443, None)):
                return address
        except (ValueError, TypeError):
            pass
        raise MarketError("Upstox returned an invalid WebSocket destination", 502)

    async def change_connection(self, settings):
        async with self.control:
            if self.task:
                self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)
                self.task = None
            with self.lock:
                self.enabled = settings.enabled
                self.connection = "CONNECTING" if settings.enabled else "DISCONNECTED"
                self.quotes.clear()
                self.instruments.clear()
                self.subscribed.clear()
                self.candle_cache.clear()
                self.segments.clear()
                self.last_tick = None
                self.subscription_count = 0
                self.full_depth_count = 0
                self.last_rest_quote_at = None
                self.tick_count = 0
            if settings.enabled:
                self.task = asyncio.create_task(self.run(settings))

    async def run(self, settings):
        delay = 2
        while True:
            try:
                keys = await run_in_threadpool(self.keys, settings)
                uri = await run_in_threadpool(self.authorize_socket, settings)
                async with self.socket(uri, open_timeout=10, close_timeout=2, max_size=2_000_000,
                                       proxy=None, logger=WS_LOG) as stream:
                    reverse = {key: symbol for symbol, key in keys.items()}
                    modes = self.subscription_modes(reverse, settings)
                    for mode in ("full", "ltpc"):
                        await self.send_subscription(stream, "sub", [key for key, value in modes.items() if value == mode], mode)
                    with self.lock:
                        self.connection = "CONNECTED"
                        self.subscription_count = len(reverse)
                        self.full_depth_count = sum(mode == "full" for mode in modes.values())
                        self.subscribed = set(reverse.values())
                    async with asyncio.TaskGroup() as tasks:
                        reader = tasks.create_task(self.read_socket(stream, reverse))
                        rotation = tasks.create_task(self.rotate_socket(stream, reverse, settings, modes))
                        watchdog = tasks.create_task(self.watch_socket())
                        await reader
                        rotation.cancel()
                        watchdog.cancel()
                    delay = 2
                raise MarketError("Upstox closed the market stream")
            except asyncio.CancelledError:
                raise
            except Exception as error:
                safe = error if isinstance(error, MarketError) else MarketError("Upstox market stream failed")
                self.record("WebSocket V3", safe)
                terminal = safe.status in (401, 403)
                with self.lock:
                    self.connection = "AUTH_FAILED" if terminal else "RECONNECTING"
                    self.quotes.clear()
                    self.segments.clear()
                    self.subscription_count = 0
                    self.full_depth_count = 0
                    self.subscribed.clear()
                if terminal:
                    return
                self.reconnect_count += 1
                await asyncio.sleep(max(delay + uniform(0, 1), safe.retry_after or 0))
                delay = min(delay * 2, 60)

    @staticmethod
    async def send_subscription(stream, method, keys, mode="ltpc"):
        if keys:
            await stream.send(json.dumps({"guid": str(uuid4()), "method": method,
                "data": {"mode": mode, "instrumentKeys": list(keys)}}).encode())

    def subscription_modes(self, reverse, settings):
        with self.lock:
            order = tuple(dict.fromkeys([*self.priority, *self.discovery_priority, *reverse.values()]))
        equities = {symbol: key for key, symbol in reverse.items() if "_EQ|" in key}
        _, limit = effective_stream_limits(settings)
        full = {equities[symbol] for symbol in [name for name in order if name in equities][:limit]}
        return {key: "full" if key in full else "ltpc" for key in reverse}

    async def read_socket(self, stream, reverse):
        async for frame in stream:
            if isinstance(frame, bytes):
                try:
                    self.accept_frame(frame, reverse)
                except DecodeError:
                    self.invalid_frames += 1

    async def watch_socket(self):
        connected = time()
        while True:
            await asyncio.sleep(10)
            now = time()
            with self.lock:
                opened = any(status == "NORMAL_OPEN" for segment, status in self.segments.items() if segment in {"NSE_EQ", "BSE_EQ"})
                if opened and now - max(connected, self.last_frame_at or 0) > 90:
                    self.last_gap_at = now
                    raise MarketError("No market frames received while cash trading was open")

    def prioritize(self, symbols):
        desired = tuple(dict.fromkeys(symbols))
        with self.lock:
            if desired == self.priority:
                return
            self.priority = desired
        self.subscription_updates.set()

    def set_discovery_priorities(self, candidates, exploration):
        with self.lock:
            if candidates == self.discovery_priority and exploration == self.exploration:
                return
            self.discovery_priority = dict(candidates)
            self.exploration = tuple(exploration)
        self.subscription_updates.set()

    def focus_instrument(self, symbol):
        with self.lock:
            self.user_focus = (symbol, time() + 180)
            task = self.task
        if task:
            task.get_loop().call_soon_threadsafe(self.subscription_updates.set)

    async def rotate_socket(self, stream, reverse, settings, modes=None):
        while settings.rotate_subscriptions:
            await self.subscription_updates.wait()
            self.subscription_updates.clear()
            desired = {key: symbol for symbol, key in (await run_in_threadpool(self.keys, settings)).items()}
            next_modes = self.subscription_modes(desired, settings) if modes is not None else dict.fromkeys(desired, "ltpc")
            await self.send_subscription(stream, "unsub", reverse.keys() - desired.keys())
            if modes is not None:
                for mode in ("full", "ltpc"):
                    await self.send_subscription(stream, "change_mode", [key for key in desired.keys() & reverse.keys()
                                                 if next_modes[key] == mode and modes[key] != mode], mode)
                modes.clear()
                modes.update(next_modes)
            for mode in ("full", "ltpc"):
                await self.send_subscription(stream, "sub", [key for key in desired.keys() - reverse.keys() if next_modes[key] == mode], mode)
            with self.lock:
                selected = set(desired.values())
                dropped = self.subscribed - selected
                added = selected - self.subscribed
                observed = int(time())
                changes = [(name, "Removed from stream",
                            "Listing no longer available" if name not in self.catalog else "Priority expired or a higher-priority listing used the slot")
                           for name in sorted(dropped)]
                changes.extend((name, "Added to stream", self.stream_reasons.get(name, "Catalog allocation")) for name in sorted(added))
                self.subscription_changes = [{"symbol": name, "action": action, "reason": reason, "at": observed}
                                             for name, action, reason in reversed(changes[-60:])] + self.subscription_changes[:max(0, 60-len(changes))]
                for symbol in dropped:
                    self.quotes.pop(symbol, None)
                reverse.clear()
                reverse.update(desired)
                self.subscribed = selected
                self.subscription_count = len(reverse)
                self.full_depth_count = sum(mode == "full" for mode in next_modes.values())

    def accept_frame(self, frame, reverse):
        t_frame = perf_counter_ns()
        message = _FEED_FROM_STRING(frame)
        received = time()
        emitted = []
        raw_emitted = []
        isfinite = math.isfinite
        seg_cache = self._segment_cache
        max_ts = received + 5
        with self.lock:
            self.last_frame_at = received
            for segment, status in message.market_info.segment_status.items():
                self.segments[segment] = MARKET_STATUS.get(status, "UNKNOWN")
            provider_raw = message.current_ts / 1000
            provider_at = provider_raw if 0 < provider_raw <= max_ts else None
            quotes = self.quotes
            has_listeners = bool(self.tick_listeners)
            has_raw = bool(self.raw_tick_listeners)
            recv_wall_ns = int(received * 1_000_000_000) if has_raw else 0
            recv_mono_ns = t_frame if has_raw else 0
            for key, tick in message.feeds.items():
                symbol = reverse.get(key)
                if not symbol:
                    continue
                if tick.HasField("full_feed"):
                    ff = tick.full_feed
                    full = ff.market if ff.HasField("market") else None
                else:
                    full = None
                data = full.ltpc if full is not None else tick.ltpc
                ltp = data.ltp
                if has_raw:
                    seg = seg_cache.get(key)
                    if seg is None:
                        seg = key.partition("|")[0]
                        seg_cache[key] = seg
                    raw_levels = full.market_level.levels if full is not None else ()
                    raw_depth = (tuple((lv.bid_p, lv.bid_q, lv.ask_p, lv.ask_q) for lv in raw_levels[:5])
                                 if raw_levels else ())
                    raw_vol = full.volume if full is not None else None
                if not isfinite(ltp) or ltp <= 0:
                    if has_raw:
                        raw_emitted.append((key, symbol, seg, ltp, data.cp, data.ltt, raw_vol, raw_depth,
                                            recv_wall_ns, recv_mono_ns, "R1_INVALID_PRICE"))
                    continue
                last_trade = data.ltt / 1000
                if not 0 < last_trade <= max_ts:
                    if has_raw:
                        raw_emitted.append((key, symbol, seg, ltp, data.cp, data.ltt, raw_vol, raw_depth,
                                            recv_wall_ns, recv_mono_ns, "R8_BAD_TIMESTAMP"))
                    continue
                old = quotes.get(symbol)
                if old is not None:
                    old_trade = old["trade_time"]
                    if last_trade < old_trade or (last_trade == old_trade and provider_at is not None
                                                  and old.get("provider_at") is not None and provider_at < old["provider_at"]):
                        self.out_of_order += 1
                        if has_raw:
                            raw_emitted.append((key, symbol, seg, ltp, data.cp, data.ltt, raw_vol, raw_depth,
                                                recv_wall_ns, recv_mono_ns, "R3_OUT_OF_ORDER"))
                        continue
                cp = data.cp
                change = (ltp / cp - 1) * 100 if isfinite(cp) and cp > 0 else None
                if full is not None:
                    levels = full.market_level.levels
                    depth = tuple((lv.bid_p, lv.bid_q, lv.ask_p, lv.ask_q) for lv in levels[:5]
                                  if isfinite(lv.bid_p) and isfinite(lv.ask_p)) if levels else ()
                    volume = full.volume
                else:
                    depth = ()
                    volume = None
                if old is not None and (last_trade == old["trade_time"] and ltp == old["price"]
                                        and change == old["change_pct"] and depth == old["depth"] and volume == old["volume"]):
                    self.duplicates += 1
                    old["received_at"] = received
                    old["fetched_at"] = received
                    if provider_at is not None:
                        old["provider_at"] = provider_at
                    if has_raw:
                        raw_emitted.append((key, symbol, seg, ltp, cp, data.ltt, volume, raw_depth,
                                            recv_wall_ns, recv_mono_ns, "R4_DUPLICATE"))
                    continue
                seg = seg_cache.get(key)
                if seg is None:
                    seg = key.partition("|")[0]
                    seg_cache[key] = seg
                snap = {"price": ltp, "change_pct": change, "volume_ratio": None,
                        "trade_time": last_trade, "exchange_ltt": last_trade, "received_at": received,
                        "fetched_at": received, "provider_at": provider_at, "depth": depth, "volume": volume,
                        "segment": seg, "instrument_key": key}
                quotes[symbol] = snap
                self.tick_count += 1
                self.last_tick = received
                if has_listeners:
                    emitted.append((symbol, snap))
                if has_raw:
                    raw_emitted.append((key, symbol, seg, ltp, cp, data.ltt, volume, raw_depth,
                                        recv_wall_ns, recv_mono_ns, None))
        if emitted:
            for listener in tuple(self.tick_listeners):
                for symbol, snap in emitted:
                    try:
                        listener(symbol, snap)
                    except Exception:  # noqa: BLE001
                        pass
        if raw_emitted:
            for raw_listener in tuple(self.raw_tick_listeners):
                for item in raw_emitted:
                    try:
                        raw_listener(item)
                    except Exception:  # noqa: BLE001
                        pass
        self.last_frame_ns = perf_counter_ns() - t_frame

    def record_rest_quotes(
        self,
        rows: dict,
        *,
        now: float | None = None,
        max_trade_age_s: float = 300.0,
        max_fetch_age_s: float = 90.0,
    ) -> dict[str, dict]:
        """Validate and cache read-only REST fallback quotes for held position valuation.

        Rejects non-finite/non-positive prices, missing/future/stale trade times, and stale fetch times.
        Does NOT mutate `self.quotes` or weaken WS `LIVE` freshness checks in `quote_snapshot()`.
        """
        ts = time() if now is None else float(now)
        outcomes: dict[str, dict] = {}
        with self.lock:
            for symbol, entry in (rows or {}).items():
                if isinstance(entry, tuple) and len(entry) == 2:
                    quote, reason = entry
                else:
                    quote, reason = entry, None
                if not isinstance(quote, dict):
                    outcomes[symbol] = {"stored": False, "reject_reason": reason or "missing_quote"}
                    continue
                price = quote.get("price")
                trade_time = quote.get("trade_time")
                fetched_at = quote.get("fetched_at")
                volume = quote.get("volume")
                try:
                    price_f = float(price) if price is not None else float("nan")
                    trade_f = float(trade_time) if trade_time is not None else float("nan")
                    fetch_f = float(fetched_at) if fetched_at is not None else float("nan")
                except (TypeError, ValueError):
                    outcomes[symbol] = {"stored": False, "reject_reason": "invalid_numeric_fields"}
                    continue
                if not math.isfinite(price_f) or price_f <= 0:
                    outcomes[symbol] = {"stored": False, "reject_reason": "invalid_price"}
                    continue
                if not math.isfinite(trade_f) or not (0 < trade_f <= ts + 5):
                    outcomes[symbol] = {"stored": False, "reject_reason": "invalid_trade_time"}
                    continue
                if not math.isfinite(fetch_f) or not (-5 <= ts - fetch_f <= max_fetch_age_s):
                    outcomes[symbol] = {"stored": False, "reject_reason": "stale_fetch_time"}
                    continue
                if volume is not None and volume == 0:
                    outcomes[symbol] = {"stored": False, "reject_reason": "zero_volume"}
                    continue
                if ts - trade_f > max_trade_age_s:
                    outcomes[symbol] = {"stored": False, "reject_reason": "stale_trade_time"}
                    continue
                self.rest_quotes[symbol] = {
                    "price": price_f,
                    "trade_time": trade_f,
                    "fetched_at": fetch_f,
                    "change_pct": quote.get("change_pct"),
                    "bid": quote.get("bid"),
                    "ask": quote.get("ask"),
                    "bid_levels": quote.get("bid_levels"),
                    "volume": volume,
                    "instrument_key": quote.get("instrument_key"),
                    "source": "REST_FALLBACK",
                }
                outcomes[symbol] = {"stored": True, "reject_reason": None}
        return outcomes

    def position_marks(
        self,
        symbols,
        *,
        now: float | None = None,
        ws_stale_s: float = STALE_SECONDS,
        rest_max_trade_age_s: float = 300.0,
        rest_max_fetch_age_s: float = 90.0,
    ) -> dict[str, dict]:
        """Return validated mark metadata per held symbol: fresh WS `LIVE`, else validated `REST_FALLBACK`, else fail-closed."""
        ts = time() if now is None else float(now)
        out: dict[str, dict] = {}
        with self.lock:
            connected = self.connection == "CONNECTED"
            for symbol in symbols:
                ws = self.quotes.get(symbol)
                ws_reason = None
                if connected and isinstance(ws, dict):
                    price = ws.get("price")
                    trade_time = ws.get("trade_time")
                    recv_at = ws.get("received_at")
                    seg = ws.get("segment", "")
                    vol = ws.get("volume")
                    try:
                        price_f = float(price) if price is not None else float("nan")
                        trade_f = float(trade_time) if trade_time is not None else float("nan")
                        recv_f = float(recv_at) if recv_at is not None else float("nan")
                    except (TypeError, ValueError):
                        ws_reason = "invalid_ws_quote"
                    else:
                        if not math.isfinite(price_f) or price_f <= 0:
                            ws_reason = "invalid_price"
                        elif self.segments.get(seg) != "NORMAL_OPEN":
                            ws_reason = "market_closed"
                        elif seg.endswith("_EQ") and vol == 0:
                            ws_reason = "zero_volume"
                        elif not (-5 <= ts - trade_f <= ws_stale_s and -5 <= ts - recv_f <= ws_stale_s):
                            ws_reason = "stale_quote"
                        else:
                            out[symbol] = {
                                "price": price_f,
                                "source": "LIVE",
                                "quote_source": "WS_LIVE",
                                "timestamp": trade_f,
                                "fetched_at": recv_f,
                                "freshness_s": round(max(0.0, ts - trade_f), 2),
                                "fallback": False,
                                "valid": True,
                                "reject_reason": None,
                                "change_pct": ws.get("change_pct"),
                            }
                            continue
                elif not connected:
                    ws_reason = "ws_disconnected"
                rq = self.rest_quotes.get(symbol)
                rq_reason = None
                if isinstance(rq, dict):
                    price = rq.get("price")
                    trade_time = rq.get("trade_time")
                    fetched_at = rq.get("fetched_at")
                    vol = rq.get("volume")
                    try:
                        price_f = float(price) if price is not None else float("nan")
                        trade_f = float(trade_time) if trade_time is not None else float("nan")
                        fetch_f = float(fetched_at) if fetched_at is not None else float("nan")
                    except (TypeError, ValueError):
                        rq_reason = "invalid_rest_quote"
                    else:
                        if not math.isfinite(price_f) or price_f <= 0:
                            rq_reason = "invalid_price"
                        elif vol is not None and vol == 0:
                            rq_reason = "zero_volume"
                        elif not (-5 <= ts - fetch_f <= rest_max_fetch_age_s):
                            rq_reason = "stale_fetch_time"
                        elif not (-5 <= ts - trade_f <= rest_max_trade_age_s):
                            rq_reason = "stale_quote"
                        else:
                            out[symbol] = {
                                "price": price_f,
                                "source": "REST_FALLBACK",
                                "quote_source": "REST_FALLBACK",
                                "timestamp": trade_f,
                                "fetched_at": fetch_f,
                                "freshness_s": round(max(0.0, ts - trade_f), 2),
                                "fallback": True,
                                "valid": True,
                                "reject_reason": None,
                                "change_pct": rq.get("change_pct"),
                            }
                            continue
                ref = rq if isinstance(rq, dict) else (ws if isinstance(ws, dict) else None)
                ref_ts = ref.get("trade_time") if ref else None
                ref_fetch = (ref.get("fetched_at") or ref.get("received_at")) if ref else None
                freshness = round(max(0.0, ts - float(ref_ts)), 2) if isinstance(ref_ts, (int, float)) and math.isfinite(ref_ts) else None
                out[symbol] = {
                    "price": None,
                    "source": "STALE" if (ws or rq) else "MISSING",
                    "quote_source": "NONE",
                    "timestamp": ref_ts,
                    "fetched_at": ref_fetch,
                    "freshness_s": freshness,
                    "fallback": bool(rq and not ws),
                    "valid": False,
                    "reject_reason": rq_reason or ws_reason or "missing_quote",
                    "change_pct": None,
                }
        return out

    def quote_snapshot(self, symbols=None):
        now = time()
        with self.lock:
            if self.connection != "CONNECTED":
                return {}, "DISCONNECTED"
            result = {}
            selected = self.quotes.items() if symbols is None else ((symbol, self.quotes[symbol]) for symbol in symbols if symbol in self.quotes)
            for symbol, row in selected:
                fresh = (-5 <= now - row["trade_time"] <= STALE_SECONDS and
                         now - row["received_at"] <= STALE_SECONDS and
                         (not row["segment"].endswith("_EQ") or row.get("volume") != 0))
                opened = self.segments.get(row["segment"]) == "NORMAL_OPEN"
                result[symbol] = {**row, "source": "LIVE" if fresh and opened else "STALE"}
            overall = "LIVE" if any(row["source"] == "LIVE" for row in result.values()) else "STALE" if result else "WAITING"
            return result, overall

    def fee_instrument(self, symbol, tick):
        from backend.cash_equity_costs import EquityInstrument

        key = tick.get("instrument_key")
        with self.lock:
            listed = self.catalog.get(symbol) or self.instruments.get(symbol) or {}
            key = key or listed.get("instrument_key", "")
            segment, _, isin = key.partition("|")
            series = listed.get("instrument_type")
            dual_listed = segment == "BSE_EQ" and any(
                row.get("instrument_key") == "NSE_EQ|" + isin for row in self.catalog.values())
        rate = None
        if segment == "BSE_EQ":
            if series in {"A", "B"} and dual_listed:
                rate = 375
            else:
                raise MarketError("BSE paper entry needs a verified charge schedule for this scrip group", 422)
        try:
            return EquityInstrument(exchange=segment.removesuffix("_EQ"), isin=isin, bse_fee_per_crore=rate)
        except ValueError:
            raise MarketError("Verified cash-equity identity is required for transaction costs", 422) from None

    @staticmethod
    def _persist_completed_bars(store, key, interval, rows, today):
        """Best-effort idempotent INSERT OR IGNORE for completed 5m/1d bars only."""
        if store is None or interval not in {"5m", "1d"} or not rows:
            return 0
        try:
            from backend.lifecycle import day_key
            completed = [
                (key, interval, int(bar["time"]), day_key(bar["time"]),
                 float(bar["open"]), float(bar["high"]), float(bar["low"]), float(bar["close"]), int(bar["volume"]))
                for bar in rows
                if datetime.fromtimestamp(bar["time"], IST).date() < today
            ]
            if not completed:
                return 0
            with store.connect() as conn:
                cur = conn.executemany(
                    """INSERT OR IGNORE INTO candle_cache_bars(
                           instrument_key, interval, time, trade_date, open, high, low, close, volume
                       ) VALUES (?,?,?,?,?,?,?,?,?)""",
                    completed,
                )
                return max(0, cur.rowcount or 0)
        except Exception:  # noqa: BLE001
            return 0

    def candles(self, settings, symbol, interval, start=None, end=None, *, store=None):
        if store is None:
            store = getattr(self, "store", None)
        provider_interval = re.fullmatch(r"(minutes|hours)/([1-9][0-9]{0,2})", interval)
        if provider_interval:
            interval = provider_interval[2] + ("m" if provider_interval[1] == "minutes" else "h")
        interval = {"days/1": "1d", "weeks/1": "1w", "months/1": "1mo"}.get(interval, interval)
        request = (settings.enabled, settings.auth_type, settings.expires, symbol, interval, start, end, store.path if store else None)
        with self.lock:
            pending = self.candle_requests.get(request)
            if pending is None:
                self.candle_requests[request] = pending = Future()
                leader = True
            else:
                leader = False
        if not leader:
            return pending.result()
        try:
            result = self.load_candles(settings, symbol, interval, start, end, store=store)
            pending.set_result(result)
            return result
        except BaseException as error:
            pending.set_exception(error)
            raise
        finally:
            with self.lock:
                self.candle_requests.pop(request, None)

    def load_candles(self, settings, symbol, interval, start, end, *, store=None):
        intraday = re.fullmatch(r"([1-9][0-9]{0,2})(m|h)", interval)
        if intraday:
            step = int(intraday[1])
            unit = "minutes" if intraday[2] == "m" else "hours"
            if step > (300 if unit == "minutes" else 5):
                raise MarketError("Unsupported Upstox candle interval", 422)
            cap = 28 if unit == "minutes" and step <= 15 else 89
        elif interval in {"1d", "1w", "1mo"} and start:
            unit, step, cap = {"1d": ("days", 1, 3285), "1w": ("weeks", 1, 12000),
                               "1mo": ("months", 1, 12000)}[interval]
        else:
            raise MarketError("Unknown instrument or interval", 404)
        today = market_day()
        if bool(start) != bool(end) or (start and (start > end or end > today)):
            raise MarketError("Enter a valid date range ending today or earlier", 422)
        if start and (end - start).days > (365 if intraday else 12500):
            raise MarketError("Choose a longer candle interval for this date range", 422)
        if not settings.enabled:
            raise MarketError("Upstox is disconnected")
        key = self.symbol_key(settings, symbol)
        cache_key = (store.path if store else None, key, interval, start, end, today)
        with self.lock:
            cached = self.candle_cache.get(cache_key)
        if cached and monotonic() - cached[0] < (3600 if end and end < today else 15):
            return cached[1]
        tail = f"{quote(key, safe='')}/{unit}/{step}"
        periods = [(None, None)] if start is None else []
        cursor = max(start, date(2022 if intraday else 2000, 1, 1)) if start else None
        while cursor and cursor <= end:
            until = min(cursor + timedelta(days=cap - 1), end)
            periods.append((cursor, until))
            cursor = until + timedelta(days=1)
        collected = {}
        from backend import candle_cache as completed_cache
        persistent = store is not None and start is not None and interval not in {"1w", "1mo"}
        hits = checked = 0
        for since, until in periods:
            if persistent:
                closed_through = min(until, today - completed_cache.DAY)
                fetch_ranges = []
                if since <= closed_through:
                    rows, gaps = completed_cache.lookup(store, key, interval, since, closed_through)
                    collected.update((bar["time"], bar) for bar in rows)
                    checked += 1
                    hits += int(not gaps)
                    for first, last in gaps:
                        dates = self.trading_dates(key, first, last)
                        if dates is None:
                            fetch_ranges.append((first, last))
                        elif dates:
                            fetch_ranges.append((dates[0], dates[-1]))
                    hits += int(bool(gaps) and not fetch_ranges)
                if until == today and not intraday and self.trading_dates(key, today, today) != []:
                    fetch_ranges.append((today, today))
                for first, last in fetch_ranges:
                    path = f"/v3/historical-candle/{tail}/{last}/{first}"
                    rows = self.normalize_candles(self.get(settings, path))
                    bars = completed_cache.save(store, key, interval, first, last, rows) if last < today else [
                        row for row in rows if datetime.fromtimestamp(row["time"], IST).date() == today]
                    collected.update((bar["time"], bar) for bar in bars)
                if until == today and intraday and self.trading_dates(key, today, today) != []:
                    live_rows = self.normalize_candles(self.get(settings, f"/v3/historical-candle/intraday/{tail}"))
                    self._persist_completed_bars(store, key, interval, live_rows, today)
                    collected.update((bar["time"], bar) for bar in live_rows
                                     if datetime.fromtimestamp(bar["time"], IST).date() == today)
                continue
            path = f"/v3/historical-candle/{tail}/{until}/{since}" if since else f"/v3/historical-candle/intraday/{tail}"
            result = None
            historical = store is not None and until is not None and until < today
            if historical:
                with store.connect() as conn:
                    row = conn.execute("SELECT body FROM historical_candle_cache WHERE key=? AND retrieved>=?",
                                       (path, int(time()) - 172800)).fetchone()
                if row:
                    result = json.loads(row[0])
            if result is None:
                result = self.normalize_candles(self.get(settings, path))
                if historical:
                    with store.connect() as conn:
                        conn.execute("INSERT OR REPLACE INTO historical_candle_cache VALUES(?,unixepoch(),?)",
                                     (path, json.dumps(result, separators=(",", ":"))))
                        conn.execute("DELETE FROM historical_candle_cache WHERE key IN (SELECT key FROM historical_candle_cache ORDER BY retrieved DESC,rowid DESC LIMIT -1 OFFSET 120)")
            if store is not None and interval in {"5m", "1d"}:
                self._persist_completed_bars(store, key, interval, result, today)
            collected.update((bar["time"], bar) for bar in result)
        if persistent:
            completed_cache.usage(store, today, hits, checked)
        result = [collected[stamp] for stamp in sorted(collected)]
        with self.lock:
            if len(self.candle_cache) >= 50:
                self.candle_cache.pop(next(iter(self.candle_cache)))
            self.candle_cache[cache_key] = (monotonic(), result)
        return result

    @staticmethod
    def normalize_candles(body):
        try:
            result = []
            for row in body["candles"]:
                stamp = datetime.fromisoformat(row[0])
                values = [float(item) for item in row[1:5]]
                if not stamp.tzinfo or not all(math.isfinite(item) and item > 0 for item in values):
                    raise ValueError
                opening, high, low, close = values
                volume = int(row[5])
                if not low <= min(opening, close) <= max(opening, close) <= high or volume < 0:
                    raise ValueError
                result.append(dict(zip(("time", "open", "high", "low", "close", "volume"),
                                       [int(stamp.timestamp()), *values, volume])))
        except (ValueError, KeyError, TypeError, IndexError, OverflowError, OSError):
            raise MarketError("Upstox returned invalid candles", 502) from None
        return result

    def chart_data(self, store, settings, symbol, interval, start=None, end=None, period="1D"):
        today = market_day()
        if start or end:
            return "HISTORICAL", interval, self.candles(settings, symbol, interval, start, end, store=store)
        if period == "1D" and not interval.endswith(("d", "w", "mo")):
            bars = self.candles(settings, symbol, interval)
            if bars:
                return "UPSTOX_INTRADAY", interval, bars
        if period == "1D":
            bars = self.candles(settings, symbol, interval, today - timedelta(days=21), today - timedelta(days=1), store=store)
            if bars and not interval.endswith(("d", "w", "mo")):
                last_day = datetime.fromtimestamp(bars[-1]["time"], IST).date()
                bars = [bar for bar in bars if datetime.fromtimestamp(bar["time"], IST).date() == last_day]
            return "HISTORICAL", interval, bars
        if period not in CHART_PERIODS:
            raise MarketError("Unknown chart range", 422)
        days, preferred = CHART_PERIODS[period]
        resolution = preferred or interval
        start = date(today.year, 1, 1) if period == "YTD" else today - timedelta(days=days - 1) if days else date(2000, 1, 1)
        bars = self.candles(settings, symbol, resolution, start, today, store=store)
        if period in {"2D", "5D"}:
            dates = sorted({datetime.fromtimestamp(bar["time"], IST).date() for bar in bars})[-int(period[0]):]
            bars = [bar for bar in bars if datetime.fromtimestamp(bar["time"], IST).date() in dates]
        return "HISTORICAL", resolution, bars

    def scanner(self):
        quotes, _ = self.quote_snapshot()
        with self.lock:
            instruments = dict(self.instruments)
        rows = []
        for symbol, item in instruments.items():
            quote = quotes.get(symbol, {})
            change = quote.get("change_pct")
            rows.append({"symbol": symbol, "name": item.get("name", symbol), "sector": None,
                         "price": quote.get("price"), "change_pct": change, "volume_ratio": None,
                         "momentum_score": None, "source": quote.get("source", "UNAVAILABLE"),
                         "trade_time": quote.get("trade_time"), "exchange": item["segment"].split("_")[0]})
        return sorted(rows, key=lambda row: (row["source"] != "LIVE", row["change_pct"] is None,
                                            -(row["change_pct"] or 0), -(row["trade_time"] or 0), row["symbol"]))
