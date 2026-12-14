"""Read-only market-data route for the second Upstox app (Algo Execution, OAuth).

Isolation, not trust in token scopes: this credential lives in its own DPAPI file, is read only by this module, and every
request is checked against a GET-only allowlist of market-data paths before the token is loaded or any I/O happens.
The module imports nothing from the order/broker code and nothing there imports it (tests/test_s1_reachability.py)."""

import os
import re
from pathlib import Path
from urllib.parse import urlsplit

import httpx2

from backend.upstox import API, ASSET_ROOT, MarketError, MarketSettings, UpstoxMarket, request_bytes
from backend.upstox_secret import WindowsTokenStore

FLAG = "algo_data_route_enabled"
_SEG = r"[A-Za-z0-9_%.-]+"
ALLOWED = (  # quotes (full/LTP), historical + intraday candles, WebSocket feed authorize
    re.compile(r"/v[23]/market-quote/(quotes|ltp)\Z"),
    re.compile(rf"/v[23]/historical-candle/(intraday/)?{_SEG}(/{_SEG}){{2,4}}\Z"),  # key/unit/step[/to/from]
    re.compile(r"/v[23]/feed/market-data-feed/authorize\Z"),
)
_MASTER = re.compile(re.escape(urlsplit(ASSET_ROOT).path) + r"[A-Za-z-]+\.json\.gz\Z")  # instrument master


def algo_vault() -> WindowsTokenStore:
    return WindowsTokenStore(Path(os.environ.get("LOCALAPPDATA", "")) / "NexusPro" / "upstox-algo-data.dpapi")


def check_path(path: str) -> None:
    """Raise before any I/O unless `path` (API path, no query) is an allowlisted market-data path."""
    low = path.lower()
    if ("%2e" in low or "%2f" in low or "%5c" in low or "\\" in path or "?" in path or "#" in path
            or any(s in {".", ".."} for s in path.split("/")) or not any(p.fullmatch(path) for p in ALLOWED)):
        raise MarketError("This endpoint is not allowed on the read-only Algo data route", 403)


def check_url(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme == "https" and parts.hostname == urlsplit(API).hostname and not parts.query:
        return check_path(parts.path)
    if parts.scheme == "https" and parts.hostname == urlsplit(ASSET_ROOT).hostname and _MASTER.fullmatch(parts.path):
        return
    raise MarketError("This endpoint is not allowed on the read-only Algo data route", 403)


class AlgoDataRoute:
    """Same request path as the Analytics client (UpstoxMarket.get -> request_bytes) with its own token, read budget
    and 429 cooldown, behind the allowlist. There is deliberately no method other than GET."""

    def __init__(self, token_store=None, fetch=request_bytes):
        self.secrets = token_store or algo_vault()
        self._raw, self._http = fetch, None
        self.market = UpstoxMarket(token_store=self.secrets, fetch=self._fetch)

    def _fetch(self, url, params=None, token=None, **kw):
        check_url(url)
        if self._raw is not request_bytes:
            return self._raw(url, params, token)
        if self._http is None:  # lazy: no network object until the first real read
            self._http = httpx2.Client(timeout=8, follow_redirects=False, trust_env=False,
                                       limits=httpx2.Limits(max_connections=8, max_keepalive_connections=4))
        return self._raw(url, params, token, transport=self._http)

    def ready(self) -> bool:
        return self.secrets.path.is_file()

    def request(self, method: str, path: str, params=None, *, priority=False):
        if method != "GET":
            raise MarketError("The Algo data route is read-only (GET only)", 403)
        check_path(path)
        return self.market.get(MarketSettings(enabled=True), path, params, priority=priority)

    def get(self, path: str, params=None, *, priority=False):
        return self.request("GET", path, params, priority=priority)

    def settings_for(self, settings: MarketSettings) -> MarketSettings:
        """Analytics settings without its token dates (they describe the other credential)."""
        return settings.model_copy(update={"enabled": True, "created": None, "expires": None})


def algo_route(market) -> AlgoDataRoute:
    """The route bound to `market` (created on first use; tests may assign `market.algo` first)."""
    if getattr(market, "algo", None) is None:
        market.algo = AlgoDataRoute()
    return market.algo


def enabled(conn) -> bool:
    row = conn.execute("SELECT value FROM settings WHERE key=?", (FLAG,)).fetchone()
    return bool(row) and row[0] == "true"


def active_route(market, store) -> AlgoDataRoute | None:
    """The route only when the flag is on AND both the Analytics and the Algo tokens exist; else None (today's behaviour)."""
    with store.connect() as conn:
        if not enabled(conn):
            return None
    route = algo_route(market)
    return route if route.ready() and market.secrets.path.is_file() else None
