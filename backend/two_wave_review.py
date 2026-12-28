"""Item 8: Optional two-wave specialist review (default OFF) + offline replay analyzer.

Every specialist remains mandatory for any approval. Wave 2 is skipped ONLY when Wave 1
already failed to reach unanimous APPROVE, saving LLM calls without altering any outcome.
"""

from __future__ import annotations

from hashlib import sha256
import json
import sqlite3
from typing import Sequence

from pydantic import BaseModel, ConfigDict, Field

ALL_SPECIALISTS = ("Momentum", "News", "Fundamental Research", "Quantitative", "Critical Review")
DEFAULT_WAVE_1 = ("Critical Review", "Momentum", "Quantitative")
DEFAULT_WAVE_2 = ("Fundamental Research", "News")


class TwoWaveConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False  # default OFF per requirement
    wave_1: tuple[str, ...] = DEFAULT_WAVE_1
    wave_2: tuple[str, ...] = DEFAULT_WAVE_2
    full_panel_sample_pct: int = Field(20, ge=0, le=100)


def should_run_full_sample(identifier: str, sample_pct: int) -> bool:
    if sample_pct >= 100:
        return True
    if sample_pct <= 0:
        return False
    bucket = int(sha256(str(identifier).encode("utf-8")).hexdigest()[:8], 16) % 100
    return bucket < sample_pct


def should_run_wave_2(wave_1_verdicts: dict[str, str], *, enabled: bool, force_full: bool = False) -> bool:
    """Return True if Wave 2 must execute."""
    if not enabled or force_full:
        return True
    if not wave_1_verdicts:
        return True
    return all(v in ("APPROVE", "BUY") for v in wave_1_verdicts.values())


def replay_two_wave_decisions(conn: sqlite3.Connection, config: TwoWaveConfig | None = None) -> dict:
    """Replay stored decisions read-only to measure calls saved and verify outcome equivalence."""
    cfg = config or TwoWaveConfig(enabled=True)
    rows = conn.execute("SELECT id, action, reports FROM decisions ORDER BY id ASC").fetchall()
    total = len(rows)
    calls_full = 0
    calls_two_wave = 0
    mismatches = 0
    wave_2_skipped = 0

    for row in rows:
        did, action, raw_reps = row[0], row[1], row[2]
        try:
            reps = json.loads(raw_reps) if isinstance(raw_reps, str) else raw_reps
        except (ValueError, TypeError):
            continue
        if not isinstance(reps, list) or not reps:
            continue
        by_role = {str(r.get("agent")): str(r.get("verdict") or "INCOMPLETE") for r in reps if isinstance(r, dict)}
        calls_full += len(by_role)
        w1 = {r: by_role[r] for r in cfg.wave_1 if r in by_role}
        w2_count = sum(1 for r in cfg.wave_2 if r in by_role)
        force_full = should_run_full_sample(str(did), cfg.full_panel_sample_pct)
        run_w2 = should_run_wave_2(w1, enabled=True, force_full=force_full)
        if run_w2:
            calls_two_wave += len(w1) + w2_count
        else:
            calls_two_wave += len(w1)
            wave_2_skipped += 1
            # Equivalence check: skipping wave 2 must NEVER turn a BUY into non-BUY!
            if action == "BUY":
                mismatches += 1

    saved = calls_full - calls_two_wave
    return {
        "decisions_replayed": total,
        "full_panel_calls": calls_full,
        "two_wave_calls": calls_two_wave,
        "calls_saved": saved,
        "calls_saved_pct": round(100.0 * saved / max(1, calls_full), 1),
        "wave_2_skipped_decisions": wave_2_skipped,
        "outcome_mismatches": mismatches,
        "full_sample_pct": cfg.full_panel_sample_pct,
    }
