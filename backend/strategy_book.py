"""Per-horizon autonomous paper strategies (user decision 1). Each horizon has its own authorization, capital, position
cap, per-trade risk, holding period, entry thresholds and exits. Authorization defaults OFF; research never authorizes.
These limits only ever narrow an entry: sessions, the 5 approvals, investor gates and core risk checks still apply."""
from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from backend.shortlist_types import HORIZONS

DAY = 86400
SCHEMA = """CREATE TABLE IF NOT EXISTS paper_position_strategy (
  symbol TEXT PRIMARY KEY REFERENCES positions(symbol) ON DELETE CASCADE, horizon TEXT NOT NULL, entered INTEGER NOT NULL);"""


class Strategy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    authorized: bool = False
    capital_rupees: int | None = Field(1000, ge=0)
    max_positions: int = Field(1, ge=0, le=3)  # core's global cap of 3 autonomous positions still applies
    max_trade_risk_rupees: int = Field(50, ge=1, le=250)
    min_hold_days: int = Field(0, ge=0, le=3650)
    max_hold_days: int = Field(0, ge=0, le=3650)
    min_score: int = Field(0, ge=0, le=100)  # raises, never lowers, the engine's minimum score
    min_reward_risk: float = Field(1.5, ge=1.5, le=10)  # raises, never lowers, core's net 1.5 floor
    stop_pct: float = Field(2.0, gt=0, le=50)
    target_pct: float = Field(4.0, gt=0, le=500)

    @model_validator(mode="after")
    def _holding(self):
        if self.min_hold_days > self.max_hold_days:
            raise ValueError("min_hold_days must be at or below max_hold_days")
        return self


DEFAULTS = {
    "intraday": Strategy(),
    "swing": Strategy(min_hold_days=1, max_hold_days=30, stop_pct=5, target_pct=10),
    "short_term": Strategy(min_hold_days=30, max_hold_days=365, stop_pct=8, target_pct=16),
    "long_term": Strategy(min_hold_days=365, max_hold_days=1095, stop_pct=12, target_pct=30),
    "multibagger": Strategy(min_hold_days=1095, max_hold_days=3650, stop_pct=15, target_pct=45),
}


class StrategyBook(BaseModel):
    model_config = ConfigDict(extra="forbid")
    strategies: dict[str, Strategy] = Field(default_factory=lambda: dict(DEFAULTS))

    @model_validator(mode="after")
    def _horizons(self):
        if set(self.strategies) != set(HORIZONS):
            raise ValueError("strategies must list exactly: " + ", ".join(HORIZONS))
        for name, s in self.strategies.items():
            if (name == "intraday") != (s.max_hold_days == 0):
                raise ValueError("intraday holds 0 days; every other horizon needs max_hold_days of at least 1")
        return self


def load(conn) -> StrategyBook:
    row = conn.execute("SELECT value FROM settings WHERE key='strategy_book'").fetchone()
    return StrategyBook.model_validate_json(row[0]) if row else StrategyBook()


def save(store, book: StrategyBook) -> None:
    with store.connect() as conn:
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('strategy_book',?)", (book.model_dump_json(),))
        store.audit("strategy_book_applied", book.model_dump(), conn)


def authorize(store, horizon: str, **changes) -> StrategyBook:
    """Test and API convenience: authorize one horizon (plus optional field changes)."""
    with store.connect() as conn:
        book = load(conn)
    book.strategies[horizon] = Strategy.model_validate({**book.strategies[horizon].model_dump(), "authorized": True, **changes})
    book = StrategyBook.model_validate(book.model_dump())
    save(store, book)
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


def guard(conn, horizon: str, total_paise: int, *, risk_paise: int = 0, except_rotation=None, ignore_symbol=None) -> Strategy:
    """Independent per-strategy entry check inside the fill transaction. Raises ValueError."""
    s = load(conn).strategies.get(horizon)
    if not s or not s.authorized:
        raise ValueError(f"Strategy {horizon} is not authorized for autonomous paper entries")
    count, cost = _book_use(conn, horizon, except_rotation, ignore_symbol)
    if count >= s.max_positions:
        raise ValueError(f"Strategy {horizon} position limit reached")
    if s.capital_rupees is not None and cost + total_paise > s.capital_rupees * 100:
        raise ValueError(f"Strategy {horizon} capital allocation reached")
    if risk_paise > s.max_trade_risk_rupees * 100:
        raise ValueError(f"Strategy {horizon} per-trade risk limit exceeded")
    return s


def capital_room(conn, horizon: str, except_rotation=None) -> int:
    s = load(conn).strategies[horizon]
    if s.capital_rupees is None:
        from backend.lifecycle import paise
        row = conn.execute("SELECT value FROM settings WHERE key='cash'").fetchone()
        return max(0, paise(row[0])) if row and row[0] is not None else 0
    return max(0, s.capital_rupees * 100 - _book_use(conn, horizon, except_rotation)[1])


def _held(conn, now):
    book = load(conn).strategies
    for symbol, horizon, entered in conn.execute("SELECT symbol,horizon,entered FROM paper_position_strategy"):
        if horizon in book:
            yield symbol, book[horizon], now - entered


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

    return router
