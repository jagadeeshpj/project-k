"""Item 4: Session-window budget pacing with held-position & afternoon reserves + CAP_REACHED state."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
import sqlite3
from time import time

from backend.lifecycle import IST

SCHEMA = """
CREATE TABLE IF NOT EXISTS pacing_state (
    trading_day TEXT PRIMARY KEY,
    total_budget_calls INTEGER NOT NULL,
    used_calls INTEGER NOT NULL DEFAULT 0,
    used_held_calls INTEGER NOT NULL DEFAULT 0,
    state_json TEXT NOT NULL DEFAULT '{}',
    updated_at INTEGER NOT NULL
);
"""

# Regular NSE/BSE windows (IST hour*60 + minute)
WINDOWS = (
    ("open", 9 * 60 + 15, 11 * 60, 0.30),       # 30% of non-reserved pool
    ("midday", 11 * 60, 13 * 60 + 30, 0.35),    # 35%
    ("afternoon", 13 * 60 + 30, 15 * 60 + 30, 0.35),  # 35% (+ afternoon reserve)
)


def _day_str(ts: int) -> str:
    return datetime.fromtimestamp(ts, IST).date().isoformat()


def _minute_of_day(ts: int) -> int:
    dt = datetime.fromtimestamp(ts, IST)
    return dt.hour * 60 + dt.minute


def current_window(ts: int) -> str:
    mod = _minute_of_day(ts)
    for name, start, end, _ in WINDOWS:
        if start <= mod < end:
            return name
    return "pre_open" if mod < 9 * 60 + 15 else "after_hours"


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


@dataclass
class PacingDecision:
    allowed: bool
    state: str  # "OK" | "WINDOW_PACED" | "CAP_REACHED"
    reason: str | None
    window: str
    total_budget_calls: int
    used_calls: int
    remaining_calls: int
    held_reserve_calls: int
    afternoon_reserve_calls: int
    window_allowance: int
    next_window_at: str | None


class SessionPacer:
    """Spreads daily review/AI-call budget across session windows; persists to SQLite."""

    def __init__(
        self,
        store,
        *,
        held_reserve_pct: int = 0,
        afternoon_reserve_pct: int = 0,
    ):
        self.store = store
        self.held_reserve_pct = max(0, min(60, int(held_reserve_pct)))
        self.afternoon_reserve_pct = max(0, min(60, int(afternoon_reserve_pct)))
        with store.connect() as conn:
            ensure_schema(conn)

    def _load_or_init(self, conn: sqlite3.Connection, day: str, total_budget: int, now: int) -> tuple[int, int, int]:
        row = conn.execute(
            "SELECT total_budget_calls, used_calls, used_held_calls FROM pacing_state WHERE trading_day=?",
            (day,),
        ).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO pacing_state(trading_day, total_budget_calls, used_calls, used_held_calls, state_json, updated_at) VALUES(?,?,0,0,'{}',?)",
                (day, max(0, int(total_budget)), now),
            )
            return max(0, int(total_budget)), 0, 0
        return max(0, int(total_budget or row[0])), int(row[1]), int(row[2])

    def evaluate(
        self,
        total_budget_calls: int,
        *,
        calls_needed: int = 5,
        is_held_position: bool = False,
        now: int | None = None,
        used_calls_override: int | None = None,
    ) -> PacingDecision:
        ts = int(time() if now is None else now)
        day = _day_str(ts)
        win = current_window(ts)
        with self.store.connect() as conn:
            ensure_schema(conn)
            total, used, used_held = self._load_or_init(conn, day, total_budget_calls, ts)
        if used_calls_override is not None:
            used = max(0, int(used_calls_override))
            used_held = min(used_held, used)
        remaining = max(0, total - used)
        held_reserve = int(round(total * self.held_reserve_pct / 100.0))
        afternoon_reserve = int(round(total * self.afternoon_reserve_pct / 100.0))
        pool = max(0, total - held_reserve - afternoon_reserve)

        # Cumulative pool unlocked up to the current window
        cum_share = 0.0
        next_win = None
        for idx, (name, start, _end, share) in enumerate(WINDOWS):
            cum_share += share
            if name == win:
                if idx + 1 < len(WINDOWS):
                    ns = WINDOWS[idx + 1][1]
                    next_win = f"{ns // 60:02d}:{ns % 60:02d} IST"
                break
        # When no explicit reserves are configured, maximize full free capacity with zero window throttling.
        if self.held_reserve_pct == 0 and self.afternoon_reserve_pct == 0:
            window_cap = total
            next_win = None
        elif win == "afternoon":
            window_cap = total - held_reserve
        elif win in ("pre_open", "after_hours"):
            window_cap = int(round(pool * 0.30))
        else:
            window_cap = int(round(pool * cum_share))

        if remaining < calls_needed:
            return PacingDecision(
                allowed=False,
                state="CAP_REACHED",
                reason="Daily review/AI-call budget reached",
                window=win,
                total_budget_calls=total,
                used_calls=used,
                remaining_calls=remaining,
                held_reserve_calls=held_reserve,
                afternoon_reserve_calls=afternoon_reserve,
                window_allowance=max(0, window_cap - (used - used_held)),
                next_window_at=next_win,
            )

        if is_held_position:
            # Held positions may always consume the held reserve and never get starved by new candidates.
            return PacingDecision(
                allowed=True,
                state="OK",
                reason=None,
                window=win,
                total_budget_calls=total,
                used_calls=used,
                remaining_calls=remaining,
                held_reserve_calls=held_reserve,
                afternoon_reserve_calls=afternoon_reserve,
                window_allowance=remaining,
                next_window_at=next_win,
            )

        non_held_used = max(0, used - used_held)
        non_held_left = max(0, window_cap - non_held_used)
        if remaining - calls_needed < max(0, held_reserve - used_held) or non_held_left < calls_needed:
            return PacingDecision(
                allowed=False,
                state="WINDOW_PACED",
                reason=f"Budget paced for {win} window (held/afternoon reserves protected)",
                window=win,
                total_budget_calls=total,
                used_calls=used,
                remaining_calls=remaining,
                held_reserve_calls=held_reserve,
                afternoon_reserve_calls=afternoon_reserve,
                window_allowance=non_held_left,
                next_window_at=next_win,
            )

        return PacingDecision(
            allowed=True,
            state="OK",
            reason=None,
            window=win,
            total_budget_calls=total,
            used_calls=used,
            remaining_calls=remaining,
            held_reserve_calls=held_reserve,
            afternoon_reserve_calls=afternoon_reserve,
            window_allowance=non_held_left,
            next_window_at=next_win,
        )

    def record(self, calls: int, *, total_budget_calls: int = 0, is_held_position: bool = False, now: int | None = None) -> dict:
        ts = int(time() if now is None else now)
        day = _day_str(ts)
        with self.store.connect() as conn:
            ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            total, used, used_held = self._load_or_init(conn, day, total_budget_calls, ts)
            used += max(0, int(calls))
            if is_held_position:
                used_held += max(0, int(calls))
            conn.execute(
                "UPDATE pacing_state SET total_budget_calls=?, used_calls=?, used_held_calls=?, updated_at=? WHERE trading_day=?",
                (total, used, used_held, ts, day),
            )
        return {"trading_day": day, "total_budget_calls": total, "used_calls": used, "used_held_calls": used_held}

    def snapshot(self, total_budget_calls: int, *, now: int | None = None, used_calls_override: int | None = None) -> dict:
        return asdict(self.evaluate(
            total_budget_calls, calls_needed=1, is_held_position=False, now=now,
            used_calls_override=used_calls_override,
        ))
