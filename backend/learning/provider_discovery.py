"""Free-tier AI provider discovery, strict zero-cost guardrails, and usage ledger."""

from __future__ import annotations

from datetime import datetime
import math
import sqlite3
from time import time
from typing import Any

from backend.ai_router import RouterSettings
from backend.learning.distributed_schema import ensure_distributed_learning_schema
from backend.lifecycle import IST

ALLOWED_FREE_PROVIDERS = frozenset({"gemini", "groq", "openrouter", "ollama", "compatible"})
DEFAULT_PROVIDER_DAILY_CAPS: dict[str, int] = {
    "gemini": 40,
    "groq": 40,
    "openrouter": 30,
    "ollama": 100,
    "compatible": 30,
}

_CONTEXT_CEILING_TOKENS = 128_000.0
_LATENCY_HALF_SCORE_MS = 3500.0
_SUCCESS_STATUSES = frozenset({"OK", "SUCCESS", "VALID", "COMPLETED"})
_RATE_LIMITED_STATUSES = frozenset({"RATE_LIMITED", "RATE_LIMIT", "429", "QUOTA_EXHAUSTED"})
_FAILURE_STATUSES = frozenset(
    {"FAILED", "ERROR", "FAILURE", "TIMEOUT", "INVALID_OUTPUT", "INVALID", "ABORTED"}
)


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _day_ist(ts: int | float) -> str:
    return datetime.fromtimestamp(float(ts), IST).date().isoformat()


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def _field(profile: Any, name: str, default: Any = None) -> Any:
    if isinstance(profile, dict):
        return profile.get(name, default)
    return getattr(profile, name, default)


def _is_zero_rate(value: Any) -> bool:
    if isinstance(value, bool) or value is None:
        return False
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(numeric) and numeric == 0.0


def assert_verified_free_profile(profile: Any) -> None:
    """Reject any model profile that is not explicitly enabled, verified free, and zero-cost."""
    provider = str(_field(profile, "provider", "") or "").strip()
    model = str(_field(profile, "model", "") or "").strip()
    enabled = bool(_field(profile, "enabled", False))
    tier = str(_field(profile, "tier", "") or "").strip().lower()
    input_rate = _field(profile, "input_rate", None)
    output_rate = _field(profile, "output_rate", None)

    if not enabled:
        raise PermissionError(f"Profile {provider}/{model} is disabled")
    if not provider or not model:
        raise PermissionError("Profile must include both provider and model")
    provider_l = provider.lower()
    model_l = model.lower()
    if "paid" in provider_l or "paid" in model_l:
        raise PermissionError(f"Profile {provider}/{model} contains disallowed 'paid' marker")
    if provider_l not in ALLOWED_FREE_PROVIDERS:
        raise PermissionError(f"Provider {provider!r} is not in ALLOWED_FREE_PROVIDERS")
    if tier != "free":
        raise PermissionError(f"Profile {provider}/{model} tier must be 'free', got {tier!r}")
    if not _is_zero_rate(input_rate) or not _is_zero_rate(output_rate):
        raise PermissionError(
            f"Profile {provider}/{model} must have zero input_rate and output_rate"
        )
    if provider_l == "openrouter" and not model.endswith(":free"):
        raise PermissionError(
            f"OpenRouter profile {provider}/{model} must end with ':free'"
        )


def _load_router_settings(conn: sqlite3.Connection) -> RouterSettings:
    if not _table_exists(conn, "settings"):
        return RouterSettings()
    row = conn.execute("SELECT value FROM settings WHERE key='ai_router'").fetchone()
    if not row or not row[0]:
        return RouterSettings()
    try:
        return RouterSettings.model_validate_json(row[0])
    except (TypeError, ValueError):
        return RouterSettings()


def _load_circuits(conn: sqlite3.Connection) -> dict[tuple[str, str], dict[str, Any]]:
    if not _table_exists(conn, "ai_router_circuits"):
        return {}
    rows = conn.execute(
        "SELECT provider, model, failures, blocked_until, message FROM ai_router_circuits"
    ).fetchall()
    return {
        (str(row[0]), str(row[1])): {
            "provider": str(row[0]),
            "model": str(row[1]),
            "failures": int(row[2] or 0),
            "blocked_until": int(row[3] or 0),
            "message": str(row[4] or ""),
        }
        for row in rows
    }


def _load_attempt_stats(conn: sqlite3.Connection, now_ts: int) -> dict[tuple[str, str], dict[str, Any]]:
    if not _table_exists(conn, "ai_router_attempts"):
        return {}
    rows = conn.execute(
        """SELECT provider, model,
                  COUNT(*) AS attempts,
                  SUM(CASE WHEN status='FAILED' THEN 1 ELSE 0 END) AS failed,
                  AVG(CASE WHEN status='VALID' THEN latency_ms END) AS avg_latency_ms,
                  AVG(CASE WHEN status='VALID' THEN 1.0 WHEN status='INVALID_OUTPUT' THEN 0.0 END) AS reliability
             FROM ai_router_attempts
            WHERE created >= ?
            GROUP BY provider, model""",
        (now_ts - 7 * 86400,),
    ).fetchall()
    return {
        (str(row[0]), str(row[1])): {
            "attempts": int(row[2] or 0),
            "failed": int(row[3] or 0),
            "avg_latency_ms": float(row[4]) if row[4] is not None else None,
            "reliability": float(row[5]) if row[5] is not None else None,
        }
        for row in rows
    }


def _load_usage_today(conn: sqlite3.Connection, today_ist: str) -> dict[tuple[str, str], int]:
    """Load today's IST usage from learning_provider_usage."""
    if not _table_exists(conn, "learning_provider_usage"):
        return {}
    rows = conn.execute(
        """SELECT provider, model, COUNT(*) AS used
             FROM learning_provider_usage
            WHERE day_ist = ?
            GROUP BY provider, model""",
        (today_ist,),
    ).fetchall()
    return {(str(row[0]), str(row[1])): int(row[2] or 0) for row in rows}


def _load_router_usage_today(conn: sqlite3.Connection, today_ist: str) -> dict[tuple[str, str], dict[str, int]]:
    """Load today's IST usage, failures, and 429s from ai_router_attempts (shared free-tier pool)."""
    if not _table_exists(conn, "ai_router_attempts"):
        return {}
    rows = conn.execute(
        """SELECT provider, model,
                  COUNT(*) AS used,
                  SUM(CASE WHEN status IN ('FAILED', 'INVALID_OUTPUT', 'TIMEOUT', 'ERROR') THEN 1 ELSE 0 END) AS failed,
                  SUM(CASE WHEN status LIKE '%429%' OR status = 'RATE_LIMITED'
                           OR LOWER(COALESCE(reason, '')) LIKE '%429%'
                           OR LOWER(COALESCE(reason, '')) LIKE '%rate limit%'
                           THEN 1 ELSE 0 END) AS rate_limited
             FROM ai_router_attempts
            WHERE day = ?
            GROUP BY provider, model""",
        (today_ist,),
    ).fetchall()
    return {
        (str(row[0]), str(row[1])): {
            "used": int(row[2] or 0),
            "failed": int(row[3] or 0),
            "rate_limited": int(row[4] or 0),
        }
        for row in rows
    }


def _load_learning_failures_today(conn: sqlite3.Connection, today_ist: str) -> dict[tuple[str, str], dict[str, int]]:
    if not _table_exists(conn, "learning_provider_usage"):
        return {}
    rows = conn.execute(
        """SELECT provider, model,
                  SUM(CASE WHEN UPPER(status) IN ('FAILED','ERROR','FAILURE','TIMEOUT','INVALID_OUTPUT','INVALID','ABORTED') THEN 1 ELSE 0 END) AS failed,
                  SUM(CASE WHEN UPPER(status) IN ('RATE_LIMITED','RATE_LIMIT','429','QUOTA_EXHAUSTED') THEN 1 ELSE 0 END) AS rate_limited
             FROM learning_provider_usage
            WHERE day_ist = ?
            GROUP BY provider, model""",
        (today_ist,),
    ).fetchall()
    return {
        (str(row[0]), str(row[1])): {
            "failed": int(row[2] or 0),
            "rate_limited": int(row[3] or 0),
        }
        for row in rows
    }


def _load_rate_bucket_snapshots(rate_buckets: Any, now_ts: int) -> dict[tuple[str, str], dict[str, Any]]:
    if rate_buckets is None:
        return {}
    snaps = rate_buckets.all_snapshots(now=now_ts)
    return {
        (str(item["provider"]), str(item["model"])): dict(item)
        for item in snaps
        if isinstance(item, dict) and "provider" in item and "model" in item
    }


def discover_free_learning_providers(
    conn: sqlite3.Connection,
    *,
    rate_buckets: Any = None,
    provider_daily_caps: dict[str, int] | None = None,
    now: int | float | None = None,
) -> dict[str, Any]:
    """Discover and rank verified free AI model profiles available for learning tasks."""
    now_ts = int(time() if now is None else now)
    today_ist = _day_ist(now_ts)
    # Honor explicit caller caps when provided; otherwise use each verified free profile's real daily_requests.
    explicit_caps = {str(k).lower(): max(0, int(v)) for k, v in provider_daily_caps.items()} if provider_daily_caps else None

    router_settings = _load_router_settings(conn)
    disabled_providers = {str(p).lower() for p in router_settings.providers_disabled}
    circuits = _load_circuits(conn)
    attempt_stats = _load_attempt_stats(conn, now_ts)
    usage_today = _load_usage_today(conn, today_ist)
    router_usage_today = _load_router_usage_today(conn, today_ist)
    learning_fail_today = _load_learning_failures_today(conn, today_ist)
    bucket_snaps = _load_rate_bucket_snapshots(rate_buckets, now_ts)

    eligible: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []

    for profile in router_settings.profiles:
        provider = str(profile.provider)
        model = str(profile.model)
        provider_l = provider.lower()

        if provider_l in disabled_providers:
            rejected.append(
                {
                    "provider": provider,
                    "model": model,
                    "reason": "provider_disabled",
                    "detail": f"Provider {provider} is disabled in ai_router settings",
                }
            )
            continue

        try:
            assert_verified_free_profile(profile)
        except PermissionError as exc:
            rejected.append(
                {
                    "provider": provider,
                    "model": model,
                    "reason": "not_verified_free",
                    "detail": str(exc),
                }
            )
            continue

        prov_circuit = circuits.get((provider, ""), {})
        model_circuit = circuits.get((provider, model), {})
        blocked_until = max(
            int(prov_circuit.get("blocked_until") or 0),
            int(model_circuit.get("blocked_until") or 0),
        )
        if blocked_until > now_ts:
            rejected.append(
                {
                    "provider": provider,
                    "model": model,
                    "reason": "circuit_open",
                    "detail": f"Blocked until {blocked_until}",
                    "blocked_until": blocked_until,
                }
            )
            continue

        bucket = bucket_snaps.get((provider, model))
        if bucket is not None and not bucket.get("eligible", True):
            rejected.append(
                {
                    "provider": provider,
                    "model": model,
                    "reason": str(bucket.get("block_reason") or "rate_limited"),
                    "detail": "Rate-limit bucket unavailable",
                    "retry_after_s": bucket.get("retry_after_s"),
                }
            )
            continue

        if explicit_caps is not None:
            provider_cap = max(0, int(explicit_caps.get(provider_l, int(profile.daily_requests))))
            daily_cap = min(int(profile.daily_requests), provider_cap)
        else:
            daily_cap = max(0, int(profile.daily_requests))
        learning_used = int(usage_today.get((provider, model), 0))
        r_info = router_usage_today.get((provider, model), {})
        l_fail = learning_fail_today.get((provider, model), {})
        router_used = int(r_info.get("used", 0))
        used_today = router_used + learning_used
        failed_today = int(r_info.get("failed", 0)) + int(l_fail.get("failed", 0))
        rate_limited_today = int(r_info.get("rate_limited", 0)) + int(l_fail.get("rate_limited", 0))
        remaining_quota = max(0, daily_cap - used_today)
        if bucket is not None:
            rpd_remaining = bucket.get("rpd_remaining")
            rpd_reset_at = bucket.get("rpd_reset_at")
            if rpd_remaining is not None and (rpd_reset_at is None or int(rpd_reset_at) > now_ts):
                remaining_quota = min(remaining_quota, max(0, int(rpd_remaining)))

        if remaining_quota <= 0:
            rejected.append(
                {
                    "provider": provider,
                    "model": model,
                    "reason": "daily_quota_exhausted",
                    "detail": f"Used {used_today}/{daily_cap} calls on {today_ist} (router={router_used}, learning={learning_used})",
                    "daily_cap": daily_cap,
                    "used_today": used_today,
                    "router_used_today": router_used,
                    "learning_used_today": learning_used,
                    "failed_today": failed_today,
                    "rate_limited_today": rate_limited_today,
                }
            )
            continue

        stats = attempt_stats.get((provider, model), {})
        attempts = int(stats.get("attempts") or 0)
        failed = int(stats.get("failed") or 0)
        avg_latency_ms = stats.get("avg_latency_ms")
        observed_reliability = stats.get("reliability")
        reliability = (
            float(observed_reliability)
            if observed_reliability is not None
            else (0.85 if profile.json_mode else 0.70)
        )

        json_reliability = _clamp01(reliability)
        reasoning_quality = 1.0 if profile.complex else 0.6
        latency_score = (
            _clamp01(1.0 / (1.0 + max(0.0, float(avg_latency_ms)) / _LATENCY_HALF_SCORE_MS))
            if avg_latency_ms is not None
            else 0.5
        )
        context_capacity = _clamp01(float(profile.context_tokens) / _CONTEXT_CEILING_TOKENS)
        circuit_failures = int(prov_circuit.get("failures") or 0) + int(
            model_circuit.get("failures") or 0
        )
        provider_health = 1.0 - min(0.5, 0.1 * circuit_failures)
        if attempts > 0 and failed > 0:
            provider_health = min(provider_health, 1.0 - 0.4 * (failed / attempts))
        provider_health = _clamp01(provider_health)
        quota_headroom = _clamp01(remaining_quota / daily_cap) if daily_cap > 0 else 0.0

        capabilities = {
            "json_reliability": round(json_reliability, 4),
            "reasoning_quality": round(reasoning_quality, 4),
            "latency_score": round(latency_score, 4),
            "context_capacity": round(context_capacity, 4),
            "provider_health": round(provider_health, 4),
            "quota_headroom": round(quota_headroom, 4),
            "attempts": attempts,
        }
        routing_score = round(
            0.25 * json_reliability
            + 0.20 * provider_health
            + 0.15 * reasoning_quality
            + 0.15 * latency_score
            + 0.10 * context_capacity
            + 0.15 * quota_headroom,
            4,
        )

        eligible.append(
            {
                "provider": provider,
                "model": model,
                "tier": str(profile.tier),
                "complex": bool(profile.complex),
                "json_mode": bool(profile.json_mode),
                "context_tokens": int(profile.context_tokens),
                "daily_cap": daily_cap,
                "used_today": used_today,
                "router_used_today": router_used,
                "learning_used_today": learning_used,
                "failed_today": failed_today,
                "rate_limited_today": rate_limited_today,
                "remaining_quota": remaining_quota,
                "avg_latency_ms": round(float(avg_latency_ms), 2)
                if avg_latency_ms is not None
                else None,
                "reliability": round(json_reliability, 4),
                "routing_score": routing_score,
                "capabilities": capabilities,
            }
        )

    eligible.sort(
        key=lambda item: (
            -float(item["routing_score"]),
            -int(item["remaining_quota"]),
            item["provider"],
            item["model"],
        )
    )

    total_daily_cap = sum(int(item["daily_cap"]) for item in eligible) + sum(int(item.get("daily_cap") or 0) for item in rejected)
    total_used_today = sum(int(item["used_today"]) for item in eligible) + sum(int(item.get("used_today") or 0) for item in rejected)
    total_failed_today = sum(int(item.get("failed_today") or 0) for item in eligible) + sum(int(item.get("failed_today") or 0) for item in rejected)
    total_remaining = sum(int(item["remaining_quota"]) for item in eligible)
    all_exhausted = len(eligible) == 0
    deferral_reason: str | None = None
    if all_exhausted:
        reasons = {str(r.get("reason") or "") for r in rejected}
        if not router_settings.profiles:
            deferral_reason = "NO_VERIFIED_FREE_PROVIDERS_CONFIGURED"
        elif "daily_quota_exhausted" in reasons or "RPD_EXHAUSTED" in reasons:
            deferral_reason = "ALL_FREE_PROVIDERS_EXHAUSTED"
        elif "COOLDOWN_ACTIVE" in reasons or "RPM_EXHAUSTED" in reasons or "circuit_open" in reasons:
            deferral_reason = "ALL_FREE_PROVIDERS_RATE_LIMITED"
        else:
            deferral_reason = "NO_ELIGIBLE_FREE_PROVIDERS"

    return {
        "eligible": eligible,
        "rejected": rejected,
        "summary": {
            "configured": len(router_settings.profiles),
            "eligible": len(eligible),
            "rejected": len(rejected),
            "total_daily_cap": total_daily_cap,
            "total_used_today": total_used_today,
            "total_failed_today": total_failed_today,
            "total_remaining_quota": total_remaining,
            "all_exhausted": all_exhausted,
            "deferral_reason": deferral_reason,
            "day_ist": today_ist,
        },
    }


def record_provider_usage(
    conn: sqlite3.Connection,
    *,
    provider: str,
    model: str,
    status: str,
    task_id: str | None = None,
    task_type: str | None = None,
    tokens_in: int = 0,
    tokens_out: int = 0,
    latency_ms: float | None = None,
    error: str | None = None,
    quota_remaining: int | None = None,
    prediction_id: str | None = None,
    lesson_id: int | None = None,
    validation_result: str | None = None,
    now_ts: int | None = None,
) -> None:
    """Append a single provider usage record to learning_provider_usage."""
    if not _table_exists(conn, "learning_provider_usage"):
        ensure_distributed_learning_schema(conn)
    ts = int(time() if now_ts is None else now_ts)
    today_ist = _day_ist(ts)
    error_text = str(error)[:500] if error is not None else None
    conn.execute(
        """INSERT INTO learning_provider_usage(
               ts, day_ist, provider, model, task_id, task_type,
               tokens_in, tokens_out, latency_ms, status, error,
               quota_remaining, prediction_id, lesson_id, validation_result
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            ts,
            today_ist,
            str(provider),
            str(model),
            task_id,
            task_type,
            max(0, int(tokens_in)),
            max(0, int(tokens_out)),
            float(latency_ms) if latency_ms is not None else None,
            str(status),
            error_text,
            int(quota_remaining) if quota_remaining is not None else None,
            prediction_id,
            int(lesson_id) if lesson_id is not None else None,
            validation_result,
        ),
    )


def provider_usage_stats(conn: sqlite3.Connection, *, day_ist: str | None = None) -> dict[str, Any]:
    """Aggregate learning provider usage counts and latency by model and provider for a given IST day."""
    target_day = day_ist if day_ist is not None else _day_ist(int(time()))
    empty_totals = {
        "calls": 0,
        "successes": 0,
        "failures": 0,
        "rate_limited": 0,
        "tokens_in": 0,
        "tokens_out": 0,
        "avg_latency_ms": None,
    }
    if not _table_exists(conn, "learning_provider_usage"):
        return {
            "day_ist": target_day,
            "by_model": [],
            "by_provider": {},
            "totals": empty_totals,
        }

    success_ph = ",".join("?" for _ in _SUCCESS_STATUSES)
    rate_ph = ",".join("?" for _ in _RATE_LIMITED_STATUSES)
    fail_ph = ",".join("?" for _ in _FAILURE_STATUSES)
    params: list[Any] = [
        *sorted(_SUCCESS_STATUSES),
        *sorted(_FAILURE_STATUSES),
        *sorted(_RATE_LIMITED_STATUSES),
        target_day,
    ]
    rows = conn.execute(
        f"""SELECT provider, model,
                   COUNT(*) AS calls,
                   SUM(CASE WHEN UPPER(status) IN ({success_ph}) THEN 1 ELSE 0 END) AS successes,
                   SUM(CASE WHEN UPPER(status) IN ({fail_ph}) THEN 1 ELSE 0 END) AS failures,
                   SUM(CASE WHEN UPPER(status) IN ({rate_ph}) THEN 1 ELSE 0 END) AS rate_limited,
                   COALESCE(SUM(tokens_in), 0) AS tokens_in,
                   COALESCE(SUM(tokens_out), 0) AS tokens_out,
                   AVG(latency_ms) AS avg_latency_ms,
                   SUM(CASE WHEN latency_ms IS NOT NULL THEN latency_ms ELSE 0 END) AS latency_sum,
                   SUM(CASE WHEN latency_ms IS NOT NULL THEN 1 ELSE 0 END) AS latency_count
              FROM learning_provider_usage
             WHERE day_ist = ?
             GROUP BY provider, model
             ORDER BY provider, model""",
        params,
    ).fetchall()

    by_model: list[dict[str, Any]] = []
    prov_acc: dict[str, dict[str, Any]] = {}
    tot_lat_sum = 0.0
    tot_lat_cnt = 0
    totals = {
        "calls": 0,
        "successes": 0,
        "failures": 0,
        "rate_limited": 0,
        "tokens_in": 0,
        "tokens_out": 0,
    }

    for row in rows:
        provider = str(row[0])
        model = str(row[1])
        calls = int(row[2] or 0)
        successes = int(row[3] or 0)
        failures = int(row[4] or 0)
        rate_limited = int(row[5] or 0)
        tokens_in = int(row[6] or 0)
        tokens_out = int(row[7] or 0)
        avg_lat = round(float(row[8]), 2) if row[8] is not None else None
        lat_sum = float(row[9] or 0.0)
        lat_cnt = int(row[10] or 0)

        by_model.append(
            {
                "provider": provider,
                "model": model,
                "calls": calls,
                "successes": successes,
                "failures": failures,
                "rate_limited": rate_limited,
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "avg_latency_ms": avg_lat,
            }
        )

        acc = prov_acc.setdefault(
            provider,
            {
                "calls": 0,
                "successes": 0,
                "failures": 0,
                "rate_limited": 0,
                "tokens_in": 0,
                "tokens_out": 0,
                "latency_sum": 0.0,
                "latency_count": 0,
            },
        )
        acc["calls"] += calls
        acc["successes"] += successes
        acc["failures"] += failures
        acc["rate_limited"] += rate_limited
        acc["tokens_in"] += tokens_in
        acc["tokens_out"] += tokens_out
        acc["latency_sum"] += lat_sum
        acc["latency_count"] += lat_cnt

        totals["calls"] += calls
        totals["successes"] += successes
        totals["failures"] += failures
        totals["rate_limited"] += rate_limited
        totals["tokens_in"] += tokens_in
        totals["tokens_out"] += tokens_out
        tot_lat_sum += lat_sum
        tot_lat_cnt += lat_cnt

    by_provider: dict[str, dict[str, Any]] = {}
    for provider, acc in prov_acc.items():
        avg_lat = (
            round(acc["latency_sum"] / acc["latency_count"], 2)
            if acc["latency_count"] > 0
            else None
        )
        by_provider[provider] = {
            "calls": acc["calls"],
            "successes": acc["successes"],
            "failures": acc["failures"],
            "rate_limited": acc["rate_limited"],
            "tokens_in": acc["tokens_in"],
            "tokens_out": acc["tokens_out"],
            "avg_latency_ms": avg_lat,
        }

    return {
        "day_ist": target_day,
        "by_model": by_model,
        "by_provider": by_provider,
        "totals": {
            **totals,
            "avg_latency_ms": round(tot_lat_sum / tot_lat_cnt, 2) if tot_lat_cnt > 0 else None,
        },
    }
