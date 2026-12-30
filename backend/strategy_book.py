"""Per-horizon autonomous paper strategies (user decision 1).

Each horizon (Intraday, Swing, Positional/`short_term`, Long-term, Multibagger Research)
has independent authorization, risk budget, exposure limits, holding period, entry/exit
policies, indicator/fundamental requirements, and data-freshness limits.

Safety invariants:
- Authorization defaults OFF for every strategy; research and presets NEVER auto-authorize.
- `multibagger` defaults to `research_only=True` so speculative ideas stay separated from
  approved trade candidates.
- All limits only narrow an entry: sessions, 5 specialist approvals, investor gates,
  deterministic Risk Guardian, and Emergency Stop still apply to every trade.
- `SCHEMA_VERSION` stays 18; additive history/arbitration tables are created idempotently
  via `CREATE TABLE IF NOT EXISTS` for clean rollback compatibility.
"""
from __future__ import annotations

import json
import re
import sqlite3
from time import time
from typing import Any, Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from backend.shortlist_types import HORIZONS

DAY = 86400
_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

STRATEGY_ALIASES: dict[str, str] = {
    "positional": "short_term",
    "multibagger_research": "multibagger",
}

STRATEGY_DISPLAY_NAMES: dict[str, str] = {
    "intraday": "Intraday",
    "swing": "Swing",
    "short_term": "Positional",
    "long_term": "Long-term",
    "multibagger": "Multibagger Research",
}

STOP_POLICIES = ("fixed_pct", "atr", "structure", "trailing", "thesis")
EXIT_POLICIES = (
    "same_day_square_off",
    "trailing_stop",
    "multi_week_thesis",
    "thesis_based",
    "research_only",
)

SCHEMA = """CREATE TABLE IF NOT EXISTS paper_position_strategy (
  symbol TEXT PRIMARY KEY REFERENCES positions(symbol) ON DELETE CASCADE, horizon TEXT NOT NULL, entered INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS strategy_config_history (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  version_id TEXT NOT NULL UNIQUE,
  saved_at INTEGER NOT NULL,
  reason TEXT NOT NULL DEFAULT 'manual',
  payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_strategy_config_history_saved_at ON strategy_config_history(saved_at DESC);
CREATE TABLE IF NOT EXISTS strategy_arbitration_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts INTEGER NOT NULL,
  symbol TEXT NOT NULL,
  winner_horizon TEXT,
  verdict TEXT NOT NULL,
  candidate_horizons_json TEXT NOT NULL,
  reason TEXT NOT NULL,
  details_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_strategy_arbitration_sym_ts ON strategy_arbitration_log(symbol, ts DESC);"""


def canonical_horizon(name: str | None) -> str:
    """Normalize display/alias names ('positional' -> 'short_term', 'multibagger_research' -> 'multibagger')."""
    if name is None:
        return ""
    norm = str(name).strip().lower().replace("-", "_").replace(" ", "_")
    return STRATEGY_ALIASES.get(norm, norm)


def display_name(horizon: str) -> str:
    key = canonical_horizon(horizon)
    return STRATEGY_DISPLAY_NAMES.get(key, horizon.replace("_", " ").title())


def ensure_strategy_schema(conn: sqlite3.Connection) -> None:
    """Idempotently ensure additive strategy-history and arbitration-log tables exist."""
    for statement in SCHEMA.split(";"):
        if statement.strip():
            conn.execute(statement)


class Strategy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    authorized: bool = False
    # Optional explicit ceiling kept strictly for backward compatibility with legacy configs/tests.
    # Default None means dynamic sizing using available cash, risk budget, and exposure limits.
    capital_rupees: int | None = Field(None, ge=0)
    max_positions: int = Field(1, ge=0, le=10)
    max_trade_risk_rupees: int = Field(50, ge=0, le=250)
    min_hold_days: int = Field(0, ge=0, le=3650)
    max_hold_days: int = Field(0, ge=0, le=3650)
    min_score: int = Field(0, ge=0, le=100)  # raises, never lowers, the engine's minimum score
    min_reward_risk: float = Field(1.5, ge=1.5, le=10)  # raises, never lowers, core's net 1.5 floor
    stop_pct: float = Field(2.0, gt=0, le=50)
    target_pct: float = Field(4.0, gt=0, le=500)

    # Independent multi-strategy configuration (strictly additive, safe defaults)
    risk_per_trade_pct: float = Field(1.0, ge=0.0, le=5.0)
    max_position_exposure_pct: float = Field(20.0, gt=0.0, le=100.0)
    max_portfolio_exposure_pct: float = Field(60.0, gt=0.0, le=100.0)
    min_confidence: float = Field(0.60, ge=0.0, le=1.0)
    entry_cutoff_hhmm: str | None = None
    max_quote_age_seconds: int = Field(15, ge=1, le=86400)
    max_fundamental_age_days: int = Field(135, ge=1, le=730)
    eval_interval_seconds: int = Field(300, ge=15, le=604800)
    stop_policy: Literal["fixed_pct", "atr", "structure", "trailing", "thesis"] = "fixed_pct"
    exit_policy: Literal[
        "same_day_square_off",
        "trailing_stop",
        "multi_week_thesis",
        "thesis_based",
        "research_only",
    ] = "same_day_square_off"
    research_only: bool = False
    indicator_requirements: dict[str, Any] = Field(default_factory=dict)
    fundamental_requirements: dict[str, Any] = Field(default_factory=dict)
    entry_rules: dict[str, Any] = Field(default_factory=dict)
    exit_rules: dict[str, Any] = Field(default_factory=dict)

    @property
    def enabled(self) -> bool:
        return self.authorized

    @property
    def executable_order_risk_rupees(self) -> int:
        """Executable per-trade risk ceiling in INR (always 0 for research-only strategies)."""
        return 0 if self.research_only else int(self.max_trade_risk_rupees)

    @model_validator(mode="before")
    @classmethod
    def _accept_enabled_alias(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        if "enabled" in data:
            copied = dict(data)
            en = bool(copied.pop("enabled"))
            if "authorized" in copied and bool(copied["authorized"]) != en:
                raise ValueError("enabled and authorized conflict; supply matching values or only one")
            copied["authorized"] = en
            return copied
        return data

    @field_validator("entry_cutoff_hhmm")
    @classmethod
    def _validate_cutoff(cls, v: str | None) -> str | None:
        if v is None or v == "":
            return None
        s = str(v).strip()
        if not _HHMM_RE.match(s):
            raise ValueError("entry_cutoff_hhmm must be HH:MM (24-hour IST)")
        return s

    @model_validator(mode="after")
    def _holding(self):
        if self.min_hold_days > self.max_hold_days:
            raise ValueError("min_hold_days must be at or below max_hold_days")
        if self.max_position_exposure_pct > self.max_portfolio_exposure_pct:
            # Allow equal, never a single position cap above total portfolio cap
            raise ValueError("max_position_exposure_pct must be at or below max_portfolio_exposure_pct")
        if not self.research_only:
            if self.max_trade_risk_rupees < 1:
                raise ValueError("max_trade_risk_rupees must be at least 1 for executable strategies")
            if self.risk_per_trade_pct <= 0.0:
                raise ValueError("risk_per_trade_pct must be > 0 for executable strategies")
        return self


def _default_strategies() -> dict[str, Strategy]:
    return {
        "intraday": Strategy(
            authorized=False,
            capital_rupees=None,
            max_positions=1,
            max_trade_risk_rupees=50,
            min_hold_days=0,
            max_hold_days=0,
            min_score=0,
            min_reward_risk=1.5,
            stop_pct=2.0,
            target_pct=4.5,
            risk_per_trade_pct=0.5,
            max_position_exposure_pct=15.0,
            max_portfolio_exposure_pct=45.0,
            min_confidence=0.65,
            entry_cutoff_hhmm="14:00",
            max_quote_age_seconds=15,
            max_fundamental_age_days=135,
            eval_interval_seconds=60,
            stop_policy="fixed_pct",
            exit_policy="same_day_square_off",
            research_only=False,
            indicator_requirements={"require_vwap": True, "min_rvol": 1.2, "max_vwap_ext_pct": 1.5},
            fundamental_requirements={},
            entry_rules={"require_market_trend_alignment": True, "no_late_entries": True},
            exit_rules={"square_off_hhmm": "15:20", "never_carry_overnight": True},
        ),
        "swing": Strategy(
            authorized=False,
            capital_rupees=None,
            max_positions=2,
            max_trade_risk_rupees=100,
            min_hold_days=1,
            max_hold_days=30,
            min_score=0,
            min_reward_risk=1.5,
            stop_pct=5.0,
            target_pct=10.0,
            risk_per_trade_pct=1.0,
            max_position_exposure_pct=20.0,
            max_portfolio_exposure_pct=60.0,
            min_confidence=0.60,
            entry_cutoff_hhmm="15:00",
            max_quote_age_seconds=60,
            max_fundamental_age_days=135,
            eval_interval_seconds=300,
            stop_policy="trailing",
            exit_policy="trailing_stop",
            research_only=False,
            indicator_requirements={"require_rs_positive": True, "min_rvol": 1.2, "require_breakout_or_pullback": True},
            fundamental_requirements={},
            entry_rules={"require_daily_uptrend": True},
            exit_rules={"trail_after_r": 1.5, "ignore_intraday_noise": True},
        ),
        "short_term": Strategy(
            authorized=False,
            capital_rupees=None,
            max_positions=2,
            max_trade_risk_rupees=150,
            min_hold_days=30,
            max_hold_days=365,
            min_score=0,
            min_reward_risk=1.5,
            stop_pct=8.0,
            target_pct=16.0,
            risk_per_trade_pct=1.0,
            max_position_exposure_pct=20.0,
            max_portfolio_exposure_pct=70.0,
            min_confidence=0.60,
            entry_cutoff_hhmm=None,
            max_quote_age_seconds=300,
            max_fundamental_age_days=135,
            eval_interval_seconds=3600,
            stop_policy="structure",
            exit_policy="multi_week_thesis",
            research_only=False,
            indicator_requirements={"require_weekly_uptrend": True, "require_sector_strength": True},
            fundamental_requirements={"require_earnings_quality": True},
            entry_rules={"thesis_review_interval_days": 7},
            exit_rules={"exit_on_thesis_break": True, "ignore_intraday_noise": True},
        ),
        "long_term": Strategy(
            authorized=False,
            capital_rupees=None,
            max_positions=1,
            max_trade_risk_rupees=200,
            min_hold_days=365,
            max_hold_days=1095,
            min_score=0,
            min_reward_risk=1.5,
            stop_pct=12.0,
            target_pct=30.0,
            risk_per_trade_pct=1.0,
            max_position_exposure_pct=25.0,
            max_portfolio_exposure_pct=80.0,
            min_confidence=0.65,
            entry_cutoff_hhmm=None,
            max_quote_age_seconds=3600,
            max_fundamental_age_days=180,
            eval_interval_seconds=86400,
            stop_policy="thesis",
            exit_policy="thesis_based",
            research_only=False,
            indicator_requirements={},
            fundamental_requirements={
                "min_revenue_growth_pct": 10.0,
                "min_profit_growth_pct": 10.0,
                "max_debt_to_equity": 1.0,
                "min_roe_pct": 14.0,
                "require_positive_ocf": True,
            },
            entry_rules={"require_valuation_discipline": True},
            exit_rules={"exit_on_thesis_break": True, "ignore_intraday_noise": True},
        ),
        "multibagger": Strategy(
            authorized=False,
            capital_rupees=None,
            max_positions=0,
            max_trade_risk_rupees=0,
            min_hold_days=1095,
            max_hold_days=3650,
            min_score=0,
            min_reward_risk=2.0,
            stop_pct=15.0,
            target_pct=45.0,
            risk_per_trade_pct=0.0,
            max_position_exposure_pct=10.0,
            max_portfolio_exposure_pct=25.0,
            min_confidence=0.70,
            entry_cutoff_hhmm=None,
            max_quote_age_seconds=3600,
            max_fundamental_age_days=180,
            eval_interval_seconds=86400,
            stop_policy="thesis",
            exit_policy="research_only",
            research_only=True,
            indicator_requirements={},
            fundamental_requirements={
                "min_revenue_growth_pct": 20.0,
                "max_dilution_pct": 15.0,
                "require_catalyst": True,
                "max_debt_to_equity": 1.0,
            },
            entry_rules={"speculative_research_separated": True},
            exit_rules={"research_only": True, "ignore_intraday_noise": True},
        ),
    }


DEFAULTS: dict[str, Strategy] = _default_strategies()


def _build_presets() -> dict[str, dict[str, Any]]:
    """Safe presets — every preset ALWAYS keeps authorized=False."""
    base = {k: v.model_dump() for k, v in _default_strategies().items()}

    def _clone(overrides: dict[str, dict[str, Any]]) -> dict[str, Any]:
        out = {k: dict(v) for k, v in base.items()}
        for h, ch in overrides.items():
            out[h] = {**out[h], **ch, "authorized": False}
        # Validate every preset through StrategyBook so UI can never load an invalid preset
        return StrategyBook.model_validate({"strategies": out}).model_dump()["strategies"]

    return {
        "conservative": {
            "label": "Conservative",
            "description": "Tighter risk/trade, lower exposure caps, higher confidence bars. All strategies remain OFF until you enable them.",
            "strategies": _clone({
                "intraday": {"risk_per_trade_pct": 0.25, "max_trade_risk_rupees": 50, "max_position_exposure_pct": 10.0, "max_portfolio_exposure_pct": 30.0, "min_confidence": 0.75, "min_reward_risk": 2.0, "entry_cutoff_hhmm": "13:30"},
                "swing": {"risk_per_trade_pct": 0.5, "max_trade_risk_rupees": 75, "max_positions": 1, "max_position_exposure_pct": 15.0, "max_portfolio_exposure_pct": 40.0, "min_confidence": 0.70, "min_reward_risk": 2.0},
                "short_term": {"risk_per_trade_pct": 0.5, "max_trade_risk_rupees": 100, "max_positions": 1, "max_position_exposure_pct": 15.0, "max_portfolio_exposure_pct": 50.0, "min_confidence": 0.70},
                "long_term": {"risk_per_trade_pct": 0.5, "max_trade_risk_rupees": 100, "max_positions": 2, "max_position_exposure_pct": 20.0, "max_portfolio_exposure_pct": 60.0, "min_confidence": 0.75},
                "multibagger": {"research_only": True, "max_positions": 0, "max_trade_risk_rupees": 0, "risk_per_trade_pct": 0.0, "max_position_exposure_pct": 5.0, "max_portfolio_exposure_pct": 15.0, "min_confidence": 0.80},
            }),
        },
        "balanced": {
            "label": "Balanced",
            "description": "Default dynamic risk-per-trade and exposure limits. All strategies remain OFF until you enable them.",
            "strategies": _clone({}),
        },
        "active": {
            "label": "Active Research",
            "description": "More concurrent slots within core safety caps (Risk Guardian & PAPER limits unchanged). All strategies remain OFF until you enable them.",
            "strategies": _clone({
                "intraday": {"risk_per_trade_pct": 1.0, "max_trade_risk_rupees": 150, "max_positions": 3, "max_position_exposure_pct": 20.0, "max_portfolio_exposure_pct": 60.0, "min_confidence": 0.60, "entry_cutoff_hhmm": "14:00"},
                "swing": {"risk_per_trade_pct": 1.5, "max_trade_risk_rupees": 200, "max_positions": 3, "max_position_exposure_pct": 25.0, "max_portfolio_exposure_pct": 75.0, "min_confidence": 0.58},
                "short_term": {"risk_per_trade_pct": 1.5, "max_trade_risk_rupees": 200, "max_positions": 3, "max_position_exposure_pct": 25.0, "max_portfolio_exposure_pct": 80.0, "min_confidence": 0.58},
                "long_term": {"risk_per_trade_pct": 1.5, "max_trade_risk_rupees": 250, "max_positions": 4, "max_position_exposure_pct": 25.0, "max_portfolio_exposure_pct": 85.0, "min_confidence": 0.60},
                "multibagger": {"research_only": True, "max_positions": 0, "max_trade_risk_rupees": 0, "risk_per_trade_pct": 0.0, "max_position_exposure_pct": 10.0, "max_portfolio_exposure_pct": 25.0, "min_confidence": 0.70},
            }),
        },
    }


class StrategyBook(BaseModel):
    model_config = ConfigDict(extra="forbid")
    strategies: dict[str, Strategy] = Field(default_factory=_default_strategies)

    @model_validator(mode="before")
    @classmethod
    def _normalize_aliases(cls, data: Any) -> Any:
        if not isinstance(data, dict) or not isinstance(data.get("strategies"), dict):
            return data
        raw = data["strategies"]
        normalized: dict[str, Any] = {}
        for key, value in raw.items():
            canon = canonical_horizon(key)
            if canon in normalized:
                raise ValueError(f"Duplicate strategy key after alias normalization: {key} -> {canon}")
            normalized[canon] = value
        return {**data, "strategies": normalized}

    @model_validator(mode="after")
    def _horizons(self):
        if set(self.strategies) != set(HORIZONS):
            raise ValueError("strategies must list exactly: " + ", ".join(HORIZONS))
        for name, s in self.strategies.items():
            if (name == "intraday") != (s.max_hold_days == 0):
                raise ValueError("intraday holds 0 days; every other horizon needs max_hold_days of at least 1")
        return self


STRATEGY_PRESETS: dict[str, dict[str, Any]] = _build_presets()


def load(conn) -> StrategyBook:
    row = conn.execute("SELECT value FROM settings WHERE key='strategy_book'").fetchone()
    if not row:
        return StrategyBook()
    parsed = json.loads(row[0])
    # Merge newly added optional fields from DEFAULTS for legacy persisted rows without altering saved values.
    if isinstance(parsed, dict) and isinstance(parsed.get("strategies"), dict):
        merged_strats: dict[str, Any] = {}
        defaults = _default_strategies()
        for raw_key, raw_val in parsed["strategies"].items():
            canon = canonical_horizon(raw_key)
            if isinstance(raw_val, dict) and canon in defaults:
                merged_strats[canon] = {**defaults[canon].model_dump(), **raw_val}
            else:
                merged_strats[canon] = raw_val
        parsed = {**parsed, "strategies": merged_strats}
    return StrategyBook.model_validate(parsed)


def _record_history(conn: sqlite3.Connection, book: StrategyBook, *, reason: str = "manual") -> str:
    ensure_strategy_schema(conn)
    version_id = f"sb-{int(time())}-{uuid4().hex[:8]}"
    conn.execute(
        "INSERT INTO strategy_config_history(version_id, saved_at, reason, payload_json) VALUES (?,?,?,?)",
        (version_id, int(time()), reason[:64], book.model_dump_json()),
    )
    return version_id


def save(store, book: StrategyBook, *, reason: str = "manual") -> str:
    with store.connect() as conn:
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('strategy_book',?)", (book.model_dump_json(),))
        version_id = _record_history(conn, book, reason=reason)
        store.audit("strategy_book_applied", {**book.model_dump(), "version_id": version_id, "reason": reason}, conn)
    return version_id


def list_config_history(conn: sqlite3.Connection, limit: int = 20) -> list[dict[str, Any]]:
    ensure_strategy_schema(conn)
    rows = conn.execute(
        "SELECT version_id, saved_at, reason, payload_json FROM strategy_config_history ORDER BY id DESC LIMIT ?",
        (max(1, min(100, int(limit))),),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        try:
            payload = json.loads(row[3])
            strats = payload.get("strategies", {}) if isinstance(payload, dict) else {}
            enabled = [k for k, v in strats.items() if isinstance(v, dict) and v.get("authorized")]
        except (ValueError, TypeError):
            enabled = []
        out.append({
            "version_id": row[0],
            "saved_at": row[1],
            "reason": row[2],
            "enabled_strategies": sorted(enabled),
        })
    return out


def rollback_config(store, version_id: str) -> StrategyBook:
    with store.connect() as conn:
        ensure_strategy_schema(conn)
        row = conn.execute(
            "SELECT payload_json FROM strategy_config_history WHERE version_id=?",
            (version_id,),
        ).fetchone()
        if not row:
            raise ValueError(f"Strategy config version not found: {version_id}")
        book = StrategyBook.model_validate_json(row[0])
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('strategy_book',?)", (book.model_dump_json(),))
        new_version = _record_history(conn, book, reason=f"rollback:{version_id}")
        store.audit(
            "strategy_book_rolled_back",
            {"restored_from": version_id, "version_id": new_version, "strategies": book.model_dump()["strategies"]},
            conn,
        )
    return book


def authorize(store, horizon: str, **changes) -> StrategyBook:
    """Test and API convenience: authorize one horizon (plus optional field changes) without altering others."""
    canon = canonical_horizon(horizon)
    with store.connect() as conn:
        book = load(conn)
    if canon not in book.strategies:
        raise ValueError(f"Unknown strategy horizon: {horizon}")
    book.strategies[canon] = Strategy.model_validate({**book.strategies[canon].model_dump(), "authorized": True, **changes})
    book = StrategyBook.model_validate(book.model_dump())
    save(store, book, reason=f"authorize:{canon}")
    return book


def _book_use(conn, horizon, except_rotation=None, ignore_symbol=None):
    """(positions, paise) the horizon already uses: open strategy positions plus cash a pending rotation of this horizon
    (capital_sleeve) holds after its sale. A rotation's own reservation is exempt via except_rotation."""
    count, cost = conn.execute("""SELECT COUNT(*),COALESCE(SUM(p.cost_paise),0) FROM paper_position_strategy s
                                  JOIN positions p USING(symbol) WHERE s.horizon=? AND s.symbol IS NOT ?""",
                               (horizon, ignore_symbol)).fetchone()
    held, reserved = conn.execute("""SELECT COUNT(*),COALESCE(SUM(reserved_paise),0) FROM paper_rotations
        WHERE capital_sleeve=? AND status='PROCEEDS_RESERVED' AND id IS NOT ?""", (horizon, except_rotation)).fetchone()
    return count + held, cost + reserved


def guard(
    conn,
    horizon: str,
    total_paise: int,
    *,
    risk_paise: int = 0,
    except_rotation=None,
    ignore_symbol=None,
    portfolio_equity_paise: int | None = None,
    existing_exposure_paise: int | None = None,
    _defer_research_only: bool = False,
) -> Strategy:
    """Independent per-strategy entry check inside the fill transaction. Raises ValueError."""
    canon = canonical_horizon(horizon)
    s = load(conn).strategies.get(canon)
    if not s or not s.authorized:
        raise ValueError(f"Strategy {canon} is not authorized for autonomous paper entries")
    if s.research_only and _defer_research_only:
        return s
    if s.research_only:
        raise ValueError(f"Strategy {canon} is research-only and cannot place autonomous paper entries")
    count, cost = _book_use(conn, canon, except_rotation, ignore_symbol)
    if count >= s.max_positions:
        raise ValueError(f"Strategy {canon} position limit reached")
    if s.capital_rupees is not None and cost + total_paise > s.capital_rupees * 100:
        raise ValueError(f"Strategy {canon} capital allocation reached")
    if portfolio_equity_paise is not None and portfolio_equity_paise > 0:
        max_pos_paise = int(portfolio_equity_paise * (s.max_position_exposure_pct / 100.0))
        if total_paise > max_pos_paise:
            raise ValueError(f"Strategy {canon} max position exposure ({s.max_position_exposure_pct:.1f}%) exceeded")
        base_exp = cost if existing_exposure_paise is None else existing_exposure_paise
        max_port_paise = int(portfolio_equity_paise * (s.max_portfolio_exposure_pct / 100.0))
        if base_exp + total_paise > max_port_paise:
            raise ValueError(f"Strategy {canon} max portfolio exposure ({s.max_portfolio_exposure_pct:.1f}%) exceeded")
    if risk_paise > s.max_trade_risk_rupees * 100:
        raise ValueError(f"Strategy {canon} per-trade risk limit exceeded")
    return s


def capital_room(conn, horizon: str, except_rotation=None) -> int:
    canon = canonical_horizon(horizon)
    s = load(conn).strategies[canon]
    if s.capital_rupees is None:
        from backend.lifecycle import paise
        row = conn.execute("SELECT value FROM settings WHERE key='cash'").fetchone()
        return max(0, paise(row[0])) if row and row[0] is not None else 0
    return max(0, s.capital_rupees * 100 - _book_use(conn, canon, except_rotation)[1])


def _held(conn, now):
    book = load(conn).strategies
    for symbol, horizon, entered in conn.execute("SELECT symbol,horizon,entered FROM paper_position_strategy"):
        canon = canonical_horizon(horizon)
        if canon in book:
            yield symbol, book[canon], now - entered


def time_exits_due(conn, now: int) -> set[str]:
    """Positions held to their strategy's max holding period (intraday uses the session square-off instead)."""
    return {sym for sym, s, age in _held(conn, now) if s.max_hold_days and age >= s.max_hold_days * DAY}


def before_min_hold(conn, now: int) -> set[str]:
    """Positions still inside their minimum holding period: target exits wait; stop exits never do."""
    return {sym for sym, s, age in _held(conn, now) if age < s.min_hold_days * DAY}


def strategy_router(current_store, localhost_settings):
    router = APIRouter(prefix="/api")

    @router.get("/strategies")
    def get_book(request: Request):
        localhost_settings(request)
        with current_store().connect() as conn:
            return load(conn)

    @router.put("/strategies")
    async def put_book(request: Request):
        localhost_settings(request)
        try:
            book = StrategyBook.model_validate(await request.json())
        except ValidationError as error:
            first = error.errors()[0]
            raise HTTPException(422, f"{'.'.join(map(str, first['loc']))}: {first['msg']}"[:300]) from error
        except ValueError as error:
            raise HTTPException(422, "Body must be JSON") from error
        await run_in_threadpool(save, current_store(), book)
        return book

    @router.get("/strategies/presets")
    def get_presets(request: Request):
        localhost_settings(request)
        return {
            "horizons": list(HORIZONS),
            "aliases": dict(STRATEGY_ALIASES),
            "display_names": dict(STRATEGY_DISPLAY_NAMES),
            "stop_policies": list(STOP_POLICIES),
            "exit_policies": list(EXIT_POLICIES),
            "presets": STRATEGY_PRESETS,
        }

    @router.get("/strategies/history")
    def get_history(request: Request, limit: int = 20):
        localhost_settings(request)
        with current_store().connect() as conn:
            return {"history": list_config_history(conn, limit=limit)}

    @router.post("/strategies/rollback/{version_id}")
    async def post_rollback(version_id: str, request: Request):
        localhost_settings(request)
        try:
            book = await run_in_threadpool(rollback_config, current_store(), version_id)
        except ValueError as error:
            raise HTTPException(404, str(error)) from error
        return {"restored_from": version_id, "book": book.model_dump()}

    @router.get("/strategies/metrics")
    def get_metrics(request: Request):
        localhost_settings(request)
        from backend.learning.accountability import compute_strategy_performance

        with current_store().connect() as conn:
            book = load(conn)
            perf = compute_strategy_performance(conn)
            open_rows = conn.execute(
                """SELECT s.horizon, COUNT(*) AS cnt, COALESCE(SUM(p.cost_paise), 0) AS exposure_paise
                   FROM paper_position_strategy s JOIN positions p USING(symbol)
                   GROUP BY s.horizon"""
            ).fetchall()
            open_by_h = {
                canonical_horizon(r[0]): {"open_positions": int(r[1] or 0), "exposure_paise": int(r[2] or 0)}
                for r in open_rows
            }
            strategies_out = {}
            for hz in HORIZONS:
                s = book.strategies[hz]
                strategies_out[hz] = {
                    "display_name": display_name(hz),
                    "authorized": s.authorized,
                    "enabled": s.authorized,
                    "research_only": s.research_only,
                    "max_positions": s.max_positions,
                    "risk_per_trade_pct": s.risk_per_trade_pct,
                    "max_trade_risk_rupees": s.max_trade_risk_rupees,
                    "max_position_exposure_pct": s.max_position_exposure_pct,
                    "max_portfolio_exposure_pct": s.max_portfolio_exposure_pct,
                    "stop_policy": s.stop_policy,
                    "exit_policy": s.exit_policy,
                    **open_by_h.get(hz, {"open_positions": 0, "exposure_paise": 0}),
                    "performance": perf["strategies"].get(hz, {}),
                }
        return {"strategies": strategies_out, "data_notice": perf.get("data_notice")}

    return router
