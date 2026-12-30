"""Shortlist settings, IST windows, quotas and the run decision."""
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from backend.lifecycle import IST
from backend.shortlist_types import HORIZONS

log = logging.getLogger(__name__)

KEY = "proactive_shortlisting"
_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
WINDOW_NAMES = ("pre_market", "market", "after_market", "overnight", "weekend_holiday")


class Window(BaseModel):
    start: str
    end: str

    @field_validator("start", "end")
    @classmethod
    def _hhmm(cls, v):
        if not _HHMM.match(v):
            raise ValueError("expected HH:MM")
        return v


def _windows():
    return {"pre_market": Window(start="08:00", end="09:10"), "market": Window(start="09:15", end="15:30"),
            "after_market": Window(start="16:00", end="20:00"), "overnight": Window(start="20:00", end="08:00"),
            "weekend_holiday": Window(start="00:00", end="23:59")}


class ShortlistSettings(BaseModel, extra="forbid"):
    enabled: bool = True
    continuous: bool = True
    on_demand: bool = True
    scheduled: bool = True
    windows: dict[str, Window] = Field(default_factory=_windows)
    pool_size: int = Field(200, ge=20, le=1000)
    detail_size: int = Field(50, ge=5, le=200)
    ai_size: int = Field(20, ge=1, le=50)
    chunk_size: int = Field(250, ge=50, le=1000)
    horizon_quota: dict[str, float] = Field(default_factory=lambda: {
        "intraday": .30, "swing": .30, "short_term": .20, "long_term": .10, "multibagger": .10})
    weekend_quota: dict[str, float] = Field(default_factory=lambda: {
        "intraday": 0.0, "swing": 0.0, "short_term": .20, "long_term": .45, "multibagger": .35})
    rescore_minutes: int = Field(15, ge=5, le=60)
    pool_quote_minutes: int = Field(5, ge=1, le=60)
    position_quote_seconds: int = Field(60, ge=10, le=600)
    market_ai_per_cycle: int = Field(10, ge=0, le=20)
    ai_daily_calls: int = Field(150, ge=0, le=5000)
    use_verified_free_capacity: bool = False
    outstanding_ai_jobs: int = Field(2, ge=1, le=4)
    read_share_idle: float = Field(0.5, ge=0.1, le=0.5)
    read_share_session: float = Field(0.25, ge=0.1, le=0.25)
    ttl_seconds: dict[str, int] = Field(default_factory=lambda: {
        "intraday": 1800, "swing": 86400, "short_term": 259200, "long_term": 604800, "multibagger": 1209600})
    drift_pct: dict[str, float] = Field(default_factory=lambda: {
        "intraday": 1.0, "swing": 2.5, "short_term": 2.5, "long_term": 2.5, "multibagger": 2.5})
    price_move_pct: float = 2.5
    intraday_move_pct: float = 1.0
    atr_multiple: float = 2.0
    rel_volume: float = 2.5
    fundamentals_change_pct: float = 10
    deterioration_stop_fraction: float = 0.5
    better_margin: float = 10
    level_proximity_pct: float = 1.0
    multibagger_turnover: tuple[int, int] = (500_000, 50_000_000)
    multibagger_max_price: float = 2000

    @field_validator("horizon_quota", "weekend_quota")
    @classmethod
    def _quota(cls, v):
        if set(v) != set(HORIZONS):
            raise ValueError("quota must name exactly the five horizons")
        if any(x < 0 for x in v.values()) or abs(sum(v.values()) - 1) > 1e-6:
            raise ValueError("quota must be >= 0 and sum to 1")
        return v

    @model_validator(mode="after")
    def _sizes(self):
        if not self.pool_size >= self.detail_size >= self.ai_size:
            raise ValueError("pool_size >= detail_size >= ai_size required")
        return self


def _fail_closed_settings(store, error: Exception) -> ShortlistSettings:
    log.warning("Invalid %s settings (%s: %s); failing closed", KEY, type(error).__name__, error)
    try:
        from backend import activity

        with store.connect() as conn:
            activity.publish(
                conn,
                "SHORTLIST_SETTINGS_INVALID",
                "system",
                2,
                "Shortlist settings are corrupt or invalid; proactive shortlisting disabled until repaired.",
                {"key": KEY, "error": type(error).__name__},
                quiet=300,
            )
    except Exception:
        pass
    return ShortlistSettings(
        enabled=False,
        continuous=False,
        on_demand=False,
        scheduled=False,
        ai_daily_calls=0,
    )


def load_settings(store) -> ShortlistSettings:
    try:
        with store.connect() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key=?", (KEY,)).fetchone()
    except Exception as exc:
        return _fail_closed_settings(store, exc)
    if row is None:
        return ShortlistSettings()
    try:
        return ShortlistSettings.model_validate(json.loads(row[0]))
    except (json.JSONDecodeError, ValidationError, TypeError, ValueError) as exc:
        return _fail_closed_settings(store, exc)


def save_settings(store, value: ShortlistSettings) -> None:
    store.set_setting(KEY, value.model_dump_json())


@dataclass(frozen=True)
class WindowState:
    name: str
    trading_day: bool
    source: Literal["calendar", "weekday_fallback"]
    next_change_at: float


def _minutes(hhmm: str) -> int:
    return int(hhmm[:2]) * 60 + int(hhmm[3:])


def current_window(now: float, settings: ShortlistSettings, *, trading_day: bool | None) -> WindowState:
    t = datetime.fromtimestamp(now, IST)  # IST date, never UTC
    source = "calendar"
    if trading_day is None:
        trading_day, source = t.weekday() < 5, "weekday_fallback"
    midnight = t.replace(hour=0, minute=0, second=0, microsecond=0)
    if not trading_day:
        return WindowState("weekend_holiday", False, source, (midnight + timedelta(days=1)).timestamp())
    w = {**_windows(), **settings.windows}
    pre, mkt, aft = _minutes(w["pre_market"].start), _minutes(w["market"].start), _minutes(w["market"].end)
    night = _minutes(w["overnight"].start)
    m = t.hour * 60 + t.minute
    # boundaries; the gaps (09:10-09:15, 15:30-16:00) belong to the window before them
    edges = [(pre, "pre_market"), (mkt, "market"), (aft, "after_market"), (night, "overnight")]
    name, nxt = "overnight", pre + 1440 if m >= night else pre
    for i, (start, nm) in enumerate(edges):
        if m >= start:
            name = nm
            nxt = edges[i + 1][0] if i + 1 < len(edges) else pre + 1440
    if m < pre:
        name, nxt = "overnight", pre
    return WindowState(name, True, source, (midnight + timedelta(minutes=nxt)).timestamp())


def quotas(settings: ShortlistSettings, window: str) -> dict[str, dict[str, int]]:
    if window == "weekend_holiday":
        q = dict(settings.weekend_quota)
    else:
        q = dict(settings.horizon_quota)
        if window != "market":
            rest = sum(v for h, v in q.items() if h != "intraday")
            q = {h: (0.15 if h == "intraday" else v * 0.85 / rest if rest else 0.0) for h, v in q.items()}
    out = {h: {} for h in HORIZONS}
    for stage, size in (("pool", settings.pool_size), ("detail", settings.detail_size), ("ai", settings.ai_size)):
        n = {h: 0 if q[h] <= 0 else max(1, round(size * q[h])) for h in HORIZONS}
        while sum(n.values()) > size:  # trim the largest bucket that can spare one
            big = max((h for h in HORIZONS if n[h] > 1), key=lambda h: n[h], default=None)
            if big is None:
                break
            n[big] -= 1
        for h in HORIZONS:
            out[h][stage] = n[h]
    return out


@dataclass(frozen=True)
class RunDecision:
    run: bool
    reason: str
    workload: frozenset[str]


_WORKLOAD = {
    "pre_market": {"positions", "triggers", "broad_fetch", "stage1", "stage3", "briefing"},
    "market": {"positions", "pool_quotes", "broad_fetch", "stage1", "stage3", "stage4"},
    "after_market": {"positions", "broad_fetch", "stage1", "stage3", "stage4", "backfill"},
    "overnight": {"positions", "stage1", "stage3"},
    "weekend_holiday": {"positions", "broad_fetch", "stage1", "stage3", "stage4"},
}
_STOPPED = {"stage3", "stage4", "broad_fetch"}


def should_run(settings: ShortlistSettings, state: WindowState, *, emergency_stop: bool, woken: bool) -> RunDecision:
    work = set(_WORKLOAD[state.name])
    if emergency_stop:
        work -= _STOPPED
    work = frozenset(work)
    if not settings.enabled:
        return RunDecision(False, "disabled", frozenset())
    if woken and settings.on_demand:
        return RunDecision(True, "on_demand", work)
    if settings.continuous:
        return RunDecision(True, "continuous", work)
    if settings.scheduled and state.name in settings.windows:
        return RunDecision(True, "scheduled", work)
    return RunDecision(False, "outside_windows", frozenset())
