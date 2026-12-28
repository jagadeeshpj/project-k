"""Item 5: Persistent per-provider/model token buckets fed from live rate-limit headers."""

from __future__ import annotations

import json
import sqlite3
from time import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS provider_rate_limit_snapshots (
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    rpm_remaining INTEGER,
    rpm_reset_at INTEGER,
    tpm_remaining INTEGER,
    tpm_reset_at INTEGER,
    rpd_remaining INTEGER,
    rpd_reset_at INTEGER,
    cooldown_until INTEGER,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY(provider, model)
);
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


def _to_int(value) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(float(str(value).strip()))
    except (ValueError, TypeError):
        return None


def parse_rate_limit_headers(headers: dict, *, now: int | None = None) -> dict:
    """Extract normalized RPM/TPM/RPD remaining & reset epochs from provider HTTP headers."""
    ts = int(time() if now is None else now)
    low = {str(k).lower(): v for k, v in (headers or {}).items()}
    out: dict = {}

    def _reset_epoch(val) -> int | None:
        n = _to_int(val)
        if n is None:
            return None
        return n if n > 1_000_000_000 else ts + max(0, n)

    rpm = _to_int(low.get("x-ratelimit-remaining-requests") or low.get("x-ratelimit-remaining-rpm"))
    tpm = _to_int(low.get("x-ratelimit-remaining-tokens") or low.get("x-ratelimit-remaining-tpm"))
    rpd = _to_int(low.get("x-ratelimit-remaining-requests-day") or low.get("x-ratelimit-remaining-rpd"))
    if rpm is not None:
        out["rpm_remaining"] = max(0, rpm)
    if tpm is not None:
        out["tpm_remaining"] = max(0, tpm)
    if rpd is not None:
        out["rpd_remaining"] = max(0, rpd)
    if (rr := _reset_epoch(low.get("x-ratelimit-reset-requests") or low.get("retry-after"))) is not None:
        out["rpm_reset_at"] = rr
    if (tr := _reset_epoch(low.get("x-ratelimit-reset-tokens"))) is not None:
        out["tpm_reset_at"] = tr
    if (dr := _reset_epoch(low.get("x-ratelimit-reset-requests-day"))) is not None:
        out["rpd_reset_at"] = dr
    return out


class RateLimitBucketStore:
    """SQLite-persisted token bucket state: survives restarts, expires stale exhaustion, lets live headers override."""

    def __init__(self, store):
        self.store = store
        with store.connect() as conn:
            ensure_schema(conn)

    def update_from_headers(
        self,
        provider: str,
        model: str,
        headers: dict,
        *,
        cooldown_until: int | None = None,
        now: int | None = None,
    ) -> dict:
        ts = int(time() if now is None else now)
        parsed = parse_rate_limit_headers(headers, now=ts)
        with self.store.connect() as conn:
            ensure_schema(conn)
            cur = conn.execute(
                "SELECT * FROM provider_rate_limit_snapshots WHERE provider=? AND model=?",
                (provider, model),
            ).fetchone()
            base = dict(cur) if cur else {
                "provider": provider, "model": model,
                "rpm_remaining": None, "rpm_reset_at": None,
                "tpm_remaining": None, "tpm_reset_at": None,
                "rpd_remaining": None, "rpd_reset_at": None,
                "cooldown_until": None, "updated_at": ts,
            }
            # Live headers always override persisted values.
            for k, v in parsed.items():
                base[k] = v
            if cooldown_until is not None:
                base["cooldown_until"] = int(cooldown_until)
            elif parsed.get("rpm_remaining", 1) > 0 and parsed.get("rpd_remaining", 1) > 0:
                # Live non-zero header overrides stale cooldown.
                if base.get("cooldown_until") and base["cooldown_until"] <= ts:
                    base["cooldown_until"] = None
            base["updated_at"] = ts
            conn.execute(
                """INSERT OR REPLACE INTO provider_rate_limit_snapshots(
                       provider, model, rpm_remaining, rpm_reset_at, tpm_remaining, tpm_reset_at,
                       rpd_remaining, rpd_reset_at, cooldown_until, updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (
                    provider, model,
                    base["rpm_remaining"], base["rpm_reset_at"],
                    base["tpm_remaining"], base["tpm_reset_at"],
                    base["rpd_remaining"], base["rpd_reset_at"],
                    base["cooldown_until"], ts,
                ),
            )
            return base

    def can_send(self, provider: str, model: str, *, tokens_needed: int = 1, now: int | None = None) -> tuple[bool, str | None, int | None]:
        """Return `(allowed, reason, retry_after_s)`. Automatically ignores expired exhausted states."""
        ts = int(time() if now is None else now)
        with self.store.connect() as conn:
            ensure_schema(conn)
            row = conn.execute(
                "SELECT * FROM provider_rate_limit_snapshots WHERE provider=? AND model=?",
                (provider, model),
            ).fetchone()
        if row is None:
            return True, None, None
        d = dict(row)
        if d["cooldown_until"] and d["cooldown_until"] > ts:
            return False, "COOLDOWN_ACTIVE", d["cooldown_until"] - ts
        if d["rpd_remaining"] is not None and d["rpd_remaining"] <= 0:
            if d["rpd_reset_at"] is None or d["rpd_reset_at"] > ts:
                wait = (d["rpd_reset_at"] - ts) if d["rpd_reset_at"] else None
                return False, "RPD_EXHAUSTED", wait
        if d["rpm_remaining"] is not None and d["rpm_remaining"] <= 0:
            if d["rpm_reset_at"] is None or d["rpm_reset_at"] > ts:
                wait = (d["rpm_reset_at"] - ts) if d["rpm_reset_at"] else None
                return False, "RPM_EXHAUSTED", wait
        if d["tpm_remaining"] is not None and d["tpm_remaining"] < tokens_needed:
            if d["tpm_reset_at"] is None or d["tpm_reset_at"] > ts:
                wait = (d["tpm_reset_at"] - ts) if d["tpm_reset_at"] else None
                return False, "TPM_EXHAUSTED", wait
        return True, None, None

    def all_snapshots(self, *, now: int | None = None) -> list[dict]:
        ts = int(time() if now is None else now)
        with self.store.connect() as conn:
            ensure_schema(conn)
            rows = conn.execute(
                "SELECT * FROM provider_rate_limit_snapshots ORDER BY provider, model"
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            allowed, reason, wait = self.can_send(d["provider"], d["model"], now=ts)
            d["eligible"] = allowed
            d["block_reason"] = reason
            d["retry_after_s"] = wait
            out.append(d)
        return out
