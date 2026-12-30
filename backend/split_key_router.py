"""Split-Key Role Router & Date-Aware Local INR Budget Guard for NEXUS PRO.

Architecture (strictly 2-project design: 1 paid + 1 free):
- Main Brain (synthesis & final thesis): GEMINI_PAID_API_KEY (Tier 1) by default
  (NEXUS_MAIN_BRAIN_MODEL=gemini-3.8-flash), fallback order:
  paid -> free -> deterministic on budget lock, missing key, 429, 503, timeout,
  MAX_TOKENS truncation, or unparseable JSON.
- 5 Specialists (Technical, Fundamental, Sentiment, Risk/Macro, Critical Review):
  GEMINI_FREE_API_KEY exclusively (NEXUS_SPECIALIST_MODEL=gemini-3.5-flash-lite)
  with optional free-tier fallback model (NEXUS_SPECIALIST_FALLBACK_MODEL=gemma-4-31b-it)
  on the SAME free key before deterministic degradation. NEVER spills onto
  GEMINI_PAID_API_KEY unless NEXUS_ALLOW_PAID_SPECIALISTS=true (default false).
- Anti-429 throttling: dedicated free-tier Semaphore(NEXUS_FREE_MAX_CONCURRENCY=2) +
  min spacing (0.5s) + exponential backoff with jitter (max 2 retries).
- Date-aware pricing (UTC calendar date):
  - gemini-3.8-flash: $0.75 / $3.75 per 1M input/output tokens through 2026-12-31,
    automatically switching to $1.50 / $7.50 starting 2027-01-01.
  - Unrecognized paid models default conservatively to $1.50 / $7.50.
  - thoughtsTokenCount / reasoning_tokens are counted inside billable output tokens.
- Grounding (Google Search / Maps) is disabled by default so unmetered fees cannot
  bypass token-only ai_usage tracking.
- Never exposes raw API keys in any status payload, exception, or log line.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
import json
import logging
import math
import os
import random
from time import monotonic, time
from typing import Any, Awaitable, Callable

from backend.lifecycle import day_key as ist_day_key

log = logging.getLogger("nexus.split_key_router")

PAID_PROVIDER_TAG = "gemini_paid"
PAID_USAGE_TABLE = "paid_ai_usage_inr"
PAID_USAGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS paid_ai_usage_inr (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL,
    model TEXT,
    day_ist TEXT NOT NULL,
    tokens INTEGER NOT NULL,
    cost_inr REAL NOT NULL,
    currency TEXT NOT NULL DEFAULT 'INR',
    created_at INTEGER NOT NULL,
    decision_id INTEGER,
    agent TEXT,
    in_tokens INTEGER,
    out_tokens INTEGER
);
CREATE INDEX IF NOT EXISTS idx_paid_ai_usage_inr_provider_day ON paid_ai_usage_inr(provider, day_ist);
"""
_PAID_USAGE_ADDITIVE_COLS = (
    ("decision_id", "INTEGER"),
    ("agent", "TEXT"),
    ("in_tokens", "INTEGER"),
    ("out_tokens", "INTEGER"),
)
PRICING_SWITCH_DATE = "2027-01-01"  # UTC calendar date
SPECIALIST_ROLES = frozenset({
    "TECHNICAL",
    "FUNDAMENTAL",
    "SENTIMENT",
    "RISK_MACRO",
    "CRITICAL_REVIEW",
    "Momentum",
    "News",
    "Fundamental Research",
    "Quantitative",
    "Critical Review",
})


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = float(raw)
        return val if math.isfinite(val) else default
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _safe_nonneg_int(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    try:
        f = float(value)
    except (TypeError, ValueError):
        return 0
    if not math.isfinite(f) or f <= 0:
        return 0
    return int(f)


def _utc_today() -> str:
    return datetime.now(UTC).date().isoformat()


def _ist_today() -> str:
    return ist_day_key()


def _ensure_paid_usage_table(conn) -> None:
    conn.executescript(PAID_USAGE_SCHEMA)
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({PAID_USAGE_TABLE})").fetchall()}
    for col_name, col_type in _PAID_USAGE_ADDITIVE_COLS:
        if col_name not in existing:
            conn.execute(f"ALTER TABLE {PAID_USAGE_TABLE} ADD COLUMN {col_name} {col_type}")


def pricing_per_million_usd(model: str, *, as_of_date: str | None = None) -> tuple[float, float]:
    """Return (input_usd_per_1m, output_usd_per_1m) evaluated in UTC calendar date."""
    day = (as_of_date or _utc_today())[:10]
    norm = (model or "").strip().lower()
    if norm == "gemini-3.8-flash" and day < PRICING_SWITCH_DATE:
        return (0.75, 3.75)
    # 2027-01-01+ for gemini-3.8-flash, and conservative default for any unknown paid model
    return (1.50, 7.50)


@dataclass(frozen=True)
class SplitKeyConfig:
    paid_api_key: str = ""
    free_api_key: str = ""
    main_brain_model: str = "gemini-3.8-flash"
    specialist_model: str = "gemini-3.5-flash-lite"
    specialist_fallback_model: str = "gemma-4-31b-it"
    allow_paid_specialists: bool = False
    free_only: bool = True
    free_max_concurrency: int = 2
    free_min_spacing_s: float = 0.5
    paid_monthly_cap_inr: float = 800.0
    paid_daily_cap_inr: float = 45.0
    paid_max_output_tokens: int = 1200
    usd_to_inr: float = 93.0
    thinking_level: str = "low"
    enable_grounding: bool = False

    @property
    def shared_key_warning(self) -> bool:
        """True iff both paid and free keys are non-empty and identical (checked in memory only)."""
        return bool(self.paid_api_key and self.free_api_key and self.paid_api_key == self.free_api_key)

    @classmethod
    def from_env(cls) -> "SplitKeyConfig":
        rate = _env_float("NEXUS_USD_INR_RATE", float("nan"))
        if not math.isfinite(rate) or rate <= 0:
            rate = _env_float("NEXUS_USD_TO_INR", 93.0)
        return cls(
            paid_api_key=(os.environ.get("GEMINI_PAID_API_KEY") or "").strip(),
            free_api_key=(os.environ.get("GEMINI_FREE_API_KEY") or "").strip(),
            main_brain_model=(os.environ.get("NEXUS_MAIN_BRAIN_MODEL") or "gemini-3.8-flash").strip(),
            specialist_model=(os.environ.get("NEXUS_SPECIALIST_MODEL") or "gemini-3.5-flash-lite").strip(),
            specialist_fallback_model=(os.environ.get("NEXUS_SPECIALIST_FALLBACK_MODEL") or "gemma-4-31b-it").strip(),
            allow_paid_specialists=False,
            free_only=True,
            free_max_concurrency=max(1, _env_int("NEXUS_FREE_MAX_CONCURRENCY", 2)),
            free_min_spacing_s=max(0.0, _env_float("NEXUS_FREE_MIN_SPACING_S", 0.5)),
            paid_monthly_cap_inr=max(0.0, _env_float("NEXUS_PAID_MONTHLY_CAP_INR", 800.0)),
            paid_daily_cap_inr=max(0.0, _env_float("NEXUS_PAID_DAILY_CAP_INR", 45.0)),
            paid_max_output_tokens=max(128, _env_int("NEXUS_PAID_MAX_OUTPUT_TOKENS", 1200)),
            usd_to_inr=max(1.0, rate),
            thinking_level=(os.environ.get("NEXUS_PAID_THINKING_LEVEL") or "low").strip().lower(),
            enable_grounding=False,  # Grounding disabled by default to prevent unmetered charges
        )


def estimate_paid_cost_inr(
    input_tokens: Any,
    output_tokens: Any,
    *,
    model: str = "gemini-3.8-flash",
    thoughts_tokens: Any = 0,
    as_of_date: str | None = None,
    usd_to_inr: float = 93.0,
) -> float:
    """Date-aware INR cost estimate counting thoughtsTokenCount inside billable output tokens."""
    inp = _safe_nonneg_int(input_tokens)
    out = _safe_nonneg_int(output_tokens)
    thoughts = _safe_nonneg_int(thoughts_tokens)
    billable_out = out + thoughts
    rate_in, rate_out = pricing_per_million_usd(model, as_of_date=as_of_date)
    fx = float(usd_to_inr) if math.isfinite(float(usd_to_inr)) and float(usd_to_inr) > 0 else 93.0
    cost_usd = (inp / 1_000_000.0) * rate_in + (billable_out / 1_000_000.0) * rate_out
    return round(cost_usd * fx, 6)


def classify_rate_limit_reason(exc: Exception) -> str:
    """Classify a failure into RPM / TPM / RPD / HTTP_503 / TIMEOUT / MAX_TOKENS / TRUNCATED_JSON / TRANSIENT."""
    text = str(exc).lower()
    if "max_tokens" in text or "finish_reason=length" in text:
        return "MAX_TOKENS"
    if "truncated" in text or "json" in text:
        return "TRUNCATED_JSON"
    if "timeout" in text or "timed out" in text:
        return "TIMEOUT"
    if "503" in text or "unavailable" in text or "overloaded" in text:
        return "HTTP_503"
    if "rpd" in text or "per day" in text or "daily" in text:
        return "RPD"
    if "tpm" in text or "tokens per minute" in text or "token" in text:
        return "TPM"
    if "rpm" in text or "requests per minute" in text or "429" in text or "quota" in text or "rate" in text:
        return "RPM"
    return "TRANSIENT"


def build_native_gemini_payload(
    system_prompt: str,
    user_content: str,
    *,
    max_output_tokens: int = 1200,
    thinking_level: str = "low",
    json_mode: bool = True,
    enable_grounding: bool = False,
) -> dict[str, Any]:
    """Build a native Gemini REST generateContent payload with grounding disabled by default."""
    budget = 128 if thinking_level == "low" else (0 if thinking_level in {"off", "none"} else 512)
    gen_cfg: dict[str, Any] = {
        "maxOutputTokens": max(128, int(max_output_tokens)),
        "thinkingConfig": {"thinkingBudget": budget},
    }
    if json_mode:
        gen_cfg["responseMimeType"] = "application/json"
    payload: dict[str, Any] = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_content}]}],
        "generationConfig": gen_cfg,
    }
    if enable_grounding:
        payload["tools"] = [{"googleSearch": {}}]
    return payload


def build_openai_compat_payload(
    model: str,
    system_prompt: str,
    user_content: str,
    *,
    max_tokens: int = 1200,
    json_mode: bool = True,
) -> dict[str, Any]:
    """Build an OpenAI-compatible Gemini chat/completions payload with no grounding tools."""
    payload: dict[str, Any] = {
        "model": model,
        "max_tokens": max(128, int(max_tokens)),
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ],
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    return payload


def parse_gemini_response(payload: dict[str, Any]) -> dict[str, Any]:
    """Parse native Gemini OR OpenAI-compat response, capturing thoughtsTokenCount & finishReason."""
    if not isinstance(payload, dict):
        return {
            "text": "",
            "finish_reason": "UNKNOWN",
            "truncated": False,
            "input_tokens": 0,
            "output_tokens": 0,
            "thoughts_tokens": 0,
            "billable_output_tokens": 0,
        }
    if "candidates" in payload and isinstance(payload["candidates"], list) and payload["candidates"]:
        cand = payload["candidates"][0] if isinstance(payload["candidates"][0], dict) else {}
        parts = ((cand.get("content") or {}).get("parts")) or []
        text = "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict) and not p.get("thought"))
        finish_reason = str(cand.get("finishReason") or "UNKNOWN")
        um = payload.get("usageMetadata") or {}
        inp = _safe_nonneg_int(um.get("promptTokenCount"))
        out = _safe_nonneg_int(um.get("candidatesTokenCount"))
        thoughts = _safe_nonneg_int(um.get("thoughtsTokenCount"))
    elif "choices" in payload and isinstance(payload["choices"], list) and payload["choices"]:
        choice = payload["choices"][0] if isinstance(payload["choices"][0], dict) else {}
        msg = choice.get("message") or {}
        raw_content = msg.get("content")
        text = "".join(str(x.get("text", "")) for x in raw_content if isinstance(x, dict)) if isinstance(raw_content, list) else str(raw_content or "")
        finish_reason = str(choice.get("finish_reason") or "UNKNOWN")
        um = payload.get("usage") or {}
        inp = _safe_nonneg_int(um.get("prompt_tokens"))
        out = _safe_nonneg_int(um.get("completion_tokens"))
        details = um.get("completion_tokens_details") or {}
        thoughts = _safe_nonneg_int(details.get("reasoning_tokens") if isinstance(details, dict) else 0)
    else:
        return {
            "text": "",
            "finish_reason": "INVALID",
            "truncated": False,
            "input_tokens": 0,
            "output_tokens": 0,
            "thoughts_tokens": 0,
            "billable_output_tokens": 0,
        }
    return {
        "text": text,
        "finish_reason": finish_reason,
        "truncated": finish_reason.upper() in {"MAX_TOKENS", "LENGTH"},
        "input_tokens": inp,
        "output_tokens": out,
        "thoughts_tokens": thoughts,
        "billable_output_tokens": out + thoughts,
    }


def parse_json_object(text: str) -> tuple[dict[str, Any] | None, bool]:
    """Strictly parse a JSON object string; returns (obj, ok)."""
    if not isinstance(text, str) or not text.strip():
        return None, False
    try:
        obj = json.loads(text)
    except (ValueError, TypeError):
        return None, False
    if not isinstance(obj, dict):
        return None, False
    return obj, True


@dataclass(frozen=True)
class RouteDecision:
    role: str
    tier: str  # "PAID" | "FREE" | "DETERMINISTIC"
    model: str
    max_output_tokens: int | None
    reason: str
    _key_present: bool

    def as_public_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "tier": self.tier,
            "model": self.model,
            "max_output_tokens": self.max_output_tokens,
            "reason": self.reason,
            "key_configured": self._key_present,
        }


class PaidBudgetGuard:
    """Thread/async-safe local INR budget guard backed by additive paid_ai_usage_inr (never writes INR to ai_usage)."""

    def __init__(self, config: SplitKeyConfig) -> None:
        self.config = config
        self._async_lock = asyncio.Lock()

    def spend_summary(self, store, *, today: str | None = None) -> dict[str, Any]:
        day_ist = (today or _ist_today())[:10]
        day_utc = (today or _utc_today())[:10]
        month_prefix = f"{day_ist[:7]}%"
        daily_inr = 0.0
        monthly_inr = 0.0
        if store is not None:
            with store.connect() as conn:
                _ensure_paid_usage_table(conn)
                d_row = conn.execute(
                    "SELECT COALESCE(SUM(CASE WHEN typeof(cost_inr) IN ('integer','real') AND cost_inr > 0 THEN cost_inr ELSE 0.0 END), 0.0) "
                    "FROM paid_ai_usage_inr WHERE provider=? AND day_ist=?",
                    (PAID_PROVIDER_TAG, day_ist),
                ).fetchone()
                m_row = conn.execute(
                    "SELECT COALESCE(SUM(CASE WHEN typeof(cost_inr) IN ('integer','real') AND cost_inr > 0 THEN cost_inr ELSE 0.0 END), 0.0) "
                    "FROM paid_ai_usage_inr WHERE provider=? AND day_ist LIKE ?",
                    (PAID_PROVIDER_TAG, month_prefix),
                ).fetchone()
                # Read-only compatibility with any legacy pre-isolation gemini_paid INR rows in ai_usage.
                legacy_d = conn.execute(
                    "SELECT COALESCE(SUM(CASE WHEN typeof(cost) IN ('integer','real') AND cost > 0 THEN cost ELSE 0.0 END), 0.0) "
                    "FROM ai_usage WHERE provider=? AND day=?",
                    (PAID_PROVIDER_TAG, day_ist),
                ).fetchone()
                legacy_m = conn.execute(
                    "SELECT COALESCE(SUM(CASE WHEN typeof(cost) IN ('integer','real') AND cost > 0 THEN cost ELSE 0.0 END), 0.0) "
                    "FROM ai_usage WHERE provider=? AND day LIKE ?",
                    (PAID_PROVIDER_TAG, month_prefix),
                ).fetchone()
                daily_val = float(d_row[0] or 0.0) + float(legacy_d[0] or 0.0)
                monthly_val = float(m_row[0] or 0.0) + float(legacy_m[0] or 0.0)
                daily_inr = daily_val if math.isfinite(daily_val) and daily_val > 0 else 0.0
                monthly_inr = monthly_val if math.isfinite(monthly_val) and monthly_val > 0 else 0.0
        daily_locked = daily_inr >= self.config.paid_daily_cap_inr
        monthly_locked = monthly_inr >= self.config.paid_monthly_cap_inr
        locked = daily_locked or monthly_locked
        reason = None
        if monthly_locked:
            reason = f"Monthly paid INR cap reached (₹{monthly_inr:.2f} / ₹{self.config.paid_monthly_cap_inr:.2f})"
        elif daily_locked:
            reason = f"Daily paid INR cap reached (₹{daily_inr:.2f} / ₹{self.config.paid_daily_cap_inr:.2f})"
        return {
            "day_ist": day_ist,
            "day_utc": day_utc,
            "currency": "INR",
            "usage_table": PAID_USAGE_TABLE,
            "daily_inr": round(daily_inr, 4),
            "monthly_inr": round(monthly_inr, 4),
            "daily_cap_inr": round(self.config.paid_daily_cap_inr, 2),
            "monthly_cap_inr": round(self.config.paid_monthly_cap_inr, 2),
            "paid_budget_locked": locked,
            "lock_reason": reason,
        }

    def is_locked(self, store, *, today: str | None = None) -> tuple[bool, str | None]:
        summary = self.spend_summary(store, today=today)
        return bool(summary["paid_budget_locked"]), summary["lock_reason"]

    def record_usage_row(
        self,
        store,
        *,
        input_tokens: Any,
        output_tokens: Any,
        thoughts_tokens: Any = 0,
        model: str | None = None,
        day: str | None = None,
        decision_id: int | None = None,
        agent: str | None = None,
        in_tokens: int | None = None,
        out_tokens: int | None = None,
    ) -> tuple[float, int | None]:
        day_ist = (day or _ist_today())[:10]
        pricing_day = (day or _utc_today())[:10]
        mdl = model or self.config.main_brain_model
        cost_inr = estimate_paid_cost_inr(
            input_tokens,
            output_tokens,
            model=mdl,
            thoughts_tokens=thoughts_tokens,
            as_of_date=pricing_day,
            usd_to_inr=self.config.usd_to_inr,
        )
        safe_in = _safe_nonneg_int(in_tokens if in_tokens is not None else input_tokens)
        safe_out = _safe_nonneg_int(out_tokens if out_tokens is not None else output_tokens)
        total_tokens = _safe_nonneg_int(input_tokens) + _safe_nonneg_int(output_tokens) + _safe_nonneg_int(thoughts_tokens)
        with store.connect() as conn:
            _ensure_paid_usage_table(conn)
            cur = conn.execute(
                "INSERT INTO paid_ai_usage_inr("
                "provider, model, day_ist, tokens, cost_inr, currency, created_at, "
                "decision_id, agent, in_tokens, out_tokens) "
                "VALUES (?, ?, ?, ?, ?, 'INR', ?, ?, ?, ?, ?)",
                (
                    PAID_PROVIDER_TAG, mdl, day_ist, total_tokens, cost_inr, int(time()),
                    decision_id, agent, safe_in, safe_out,
                ),
            )
            rowid = cur.lastrowid
        return cost_inr, rowid

    def record_usage(
        self,
        store,
        *,
        input_tokens: Any,
        output_tokens: Any,
        thoughts_tokens: Any = 0,
        model: str | None = None,
        day: str | None = None,
        decision_id: int | None = None,
        agent: str | None = None,
        in_tokens: int | None = None,
        out_tokens: int | None = None,
    ) -> float:
        cost_inr, _ = self.record_usage_row(
            store,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            thoughts_tokens=thoughts_tokens,
            model=model,
            day=day,
            decision_id=decision_id,
            agent=agent,
            in_tokens=in_tokens,
            out_tokens=out_tokens,
        )
        return cost_inr


class SplitKeyRoleRouter:
    """Routes Main Brain to Paid Tier 1 and Specialists exclusively to Free Tier."""

    def __init__(self, config: SplitKeyConfig | None = None) -> None:
        self.config = config or SplitKeyConfig.from_env()
        self.budget = PaidBudgetGuard(self.config)
        self._free_sem = asyncio.Semaphore(self.config.free_max_concurrency)
        self._spacing_lock = asyncio.Lock()
        self._last_free_call_mono = 0.0
        self.free_degraded_count = 0
        self.free_retry_count = 0
        self.free_fallback_model_count = 0
        self.paid_fallback_count = 0

    def api_key_for_tier(self, tier: str) -> str:
        """Internal helper for outbound HTTP adapters only; never expose via API/UI."""
        if tier == "PAID":
            if self.config.free_only:
                return ""
            return self.config.paid_api_key
        if tier == "FREE":
            return self.config.free_api_key
        return ""

    def select_route(self, role: str, store=None, *, today: str | None = None) -> RouteDecision:
        is_main = role.strip().upper() == "MAIN_BRAIN"
        if self.config.free_only:
            if self.config.free_api_key:
                return RouteDecision(
                    role="MAIN_BRAIN" if is_main else role,
                    tier="FREE",
                    model=self.config.specialist_model,
                    max_output_tokens=self.config.paid_max_output_tokens if is_main else None,
                    reason="FREE_ONLY enforced: routed exclusively to free tier",
                    _key_present=True,
                )
            return RouteDecision(
                role="MAIN_BRAIN" if is_main else role,
                tier="DETERMINISTIC",
                model="deterministic_fallback",
                max_output_tokens=None,
                reason="FREE_ONLY enforced: no free key configured; degraded to deterministic fallback",
                _key_present=False,
            )
        locked, lock_reason = self.budget.is_locked(store, today=today) if store is not None else (False, None)

        if is_main:
            if self.config.paid_api_key and not locked:
                return RouteDecision(
                    role="MAIN_BRAIN",
                    tier="PAID",
                    model=self.config.main_brain_model,
                    max_output_tokens=self.config.paid_max_output_tokens,
                    reason="Main Brain routed to Tier-1 paid key within local INR caps",
                    _key_present=True,
                )
            if self.config.free_api_key:
                why = f"Paid budget locked ({lock_reason}); fell back to free tier" if locked else "Paid key not configured; fell back to free tier"
                return RouteDecision(
                    role="MAIN_BRAIN",
                    tier="FREE",
                    model=self.config.specialist_model,
                    max_output_tokens=self.config.paid_max_output_tokens,
                    reason=why,
                    _key_present=True,
                )
            why = f"Paid budget locked ({lock_reason}); no free key configured" if locked else "No Gemini API key configured"
            return RouteDecision(
                role="MAIN_BRAIN",
                tier="DETERMINISTIC",
                model="deterministic_fallback",
                max_output_tokens=None,
                reason=f"{why}; degraded to deterministic synthesis",
                _key_present=False,
            )

        if self.config.free_api_key:
            return RouteDecision(
                role=role,
                tier="FREE",
                model=self.config.specialist_model,
                max_output_tokens=None,
                reason="Specialist routed exclusively to free-tier key",
                _key_present=True,
            )
        if self.config.allow_paid_specialists and self.config.paid_api_key and not locked:
            return RouteDecision(
                role=role,
                tier="PAID",
                model=self.config.main_brain_model,
                max_output_tokens=self.config.paid_max_output_tokens,
                reason="Explicit NEXUS_ALLOW_PAID_SPECIALISTS=true override active",
                _key_present=True,
            )
        return RouteDecision(
            role=role,
            tier="DETERMINISTIC",
            model="deterministic_fallback",
            max_output_tokens=None,
            reason="Free-tier key unavailable and paid specialist spillover blocked",
            _key_present=False,
        )

    async def execute_main_brain_call(
        self,
        store,
        *,
        paid_coro_factory: Callable[[], Awaitable[dict[str, Any]]] | None,
        free_coro_factory: Callable[[], Awaitable[dict[str, Any]]] | None,
        deterministic_fallback: Callable[[], dict[str, Any]],
        today: str | None = None,
    ) -> dict[str, Any]:
        """Run Main Brain with serialized INR budget guard and paid -> free -> deterministic fallback."""
        fallback_reason = "FREE_ONLY_ENFORCED" if self.config.free_only else None
        if not self.config.free_only and self.config.paid_api_key and paid_coro_factory is not None:
            async with self.budget._async_lock:
                locked, lock_reason = self.budget.is_locked(store, today=today)
                if locked:
                    fallback_reason = lock_reason
                else:
                    try:
                        raw = await paid_coro_factory()
                        parsed = parse_gemini_response(raw)
                        if parsed["input_tokens"] or parsed["billable_output_tokens"]:
                            self.budget.record_usage(
                                store,
                                input_tokens=parsed["input_tokens"],
                                output_tokens=parsed["output_tokens"],
                                thoughts_tokens=parsed["thoughts_tokens"],
                                model=self.config.main_brain_model,
                                day=today,
                            )
                        if parsed["truncated"]:
                            fallback_reason = "MAX_TOKENS"
                        else:
                            obj, ok = parse_json_object(parsed["text"])
                            if ok:
                                return {
                                    "role": "MAIN_BRAIN",
                                    "source": "paid_tier_1",
                                    "model": self.config.main_brain_model,
                                    "degraded_reason": None,
                                    "usage": parsed,
                                    "result": obj,
                                }
                            fallback_reason = "TRUNCATED_JSON"
                    except Exception as exc:
                        fallback_reason = classify_rate_limit_reason(exc)
            self.paid_fallback_count += 1
            log.warning("Main Brain paid call degraded (%s); falling back", fallback_reason)

        if self.config.free_api_key and free_coro_factory is not None:
            try:
                raw = await free_coro_factory()
                parsed = parse_gemini_response(raw)
                if not parsed["truncated"]:
                    obj, ok = parse_json_object(parsed["text"])
                    if ok:
                        return {
                            "role": "MAIN_BRAIN",
                            "source": "free_tier_ai",
                            "model": self.config.specialist_model,
                            "degraded_reason": fallback_reason,
                            "usage": parsed,
                            "result": obj,
                        }
                fallback_reason = "MAX_TOKENS" if parsed["truncated"] else "TRUNCATED_JSON"
            except Exception as exc:
                fallback_reason = classify_rate_limit_reason(exc)

        return {
            "role": "MAIN_BRAIN",
            "source": "deterministic_fallback",
            "model": "deterministic_fallback",
            "degraded_reason": fallback_reason or "NO_KEY",
            "usage": None,
            "result": deterministic_fallback(),
        }

    async def execute_specialist_call(
        self,
        coro_factory: Callable[[], Awaitable[Any]],
        *,
        role: str,
        deterministic_fallback: Callable[[], Any],
        fallback_coro_factory: Callable[[], Awaitable[Any]] | None = None,
        max_retries: int = 2,
        base_backoff_s: float = 0.25,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> dict[str, Any]:
        """Run a free-tier specialist call with concurrency cap, spacing, backoff, free fallback model, and deterministic degradation."""
        async with self._free_sem:
            if self.config.free_min_spacing_s > 0:
                async with self._spacing_lock:
                    wait = self.config.free_min_spacing_s - (monotonic() - self._last_free_call_mono)
                    if wait > 0:
                        await sleep_fn(wait)
                    self._last_free_call_mono = monotonic()

            last_reason = "UNKNOWN"
            for attempt in range(max_retries + 1):
                try:
                    result = await coro_factory()
                    return {
                        "role": role,
                        "source": "free_tier_ai",
                        "model": self.config.specialist_model,
                        "attempts": attempt + 1,
                        "degraded_reason": None,
                        "result": result,
                    }
                except Exception as exc:
                    last_reason = classify_rate_limit_reason(exc)
                    retryable = last_reason in {"RPM", "TPM", "RPD", "HTTP_503"}
                    if retryable and attempt < max_retries:
                        self.free_retry_count += 1
                        delay = base_backoff_s * (2 ** attempt) + random.uniform(0.0, base_backoff_s)
                        log.warning(
                            "Free-tier specialist %s hit %s (attempt %d/%d); backing off %.2fs",
                            role, last_reason, attempt + 1, max_retries + 1, delay,
                        )
                        await sleep_fn(delay)
                        continue
                    break

            if fallback_coro_factory is not None and last_reason in {"RPM", "TPM", "RPD", "HTTP_503"}:
                try:
                    result = await fallback_coro_factory()
                    self.free_fallback_model_count += 1
                    return {
                        "role": role,
                        "source": "free_tier_fallback_model",
                        "model": self.config.specialist_fallback_model,
                        "attempts": max_retries + 2,
                        "degraded_reason": last_reason,
                        "result": result,
                    }
                except Exception as exc:
                    last_reason = classify_rate_limit_reason(exc)

            self.free_degraded_count += 1
            log.warning(
                "Free-tier specialist %s degraded to deterministic fallback after %s",
                role, last_reason,
            )
            return {
                "role": role,
                "source": "deterministic_fallback",
                "model": "deterministic_fallback",
                "attempts": max_retries + 1,
                "degraded_reason": last_reason,
                "result": deterministic_fallback(),
            }

    def status(self, store=None, *, today: str | None = None, providers=None) -> dict[str, Any]:
        """Public status payload. NEVER contains raw API keys."""
        spend = self.budget.spend_summary(store, today=today)
        main_route = self.select_route("MAIN_BRAIN", store, today=today)
        spec_route = self.select_route("TECHNICAL", store, today=today)
        rate_in, rate_out = pricing_per_million_usd(self.config.main_brain_model, as_of_date=spend["day_utc"])
        paid_key_configured = bool(self.config.paid_api_key)
        free_key_configured = bool(self.config.free_api_key)
        main_brain_tier = "paid_tier_1" if main_route.tier == "PAID" else main_route.tier.lower()
        main_brain_model = main_route.model
        paid_daily_cap_inr = spend["daily_cap_inr"]
        paid_monthly_cap_inr = spend["monthly_cap_inr"]
        paid_budget_locked = spend["paid_budget_locked"]
        paid_budget_lock_reason = spend["lock_reason"]
        active_in_engine_review = False
        status_only = True
        note = (
            "FREE_ONLY enforced: paid routing is disabled globally; historical INR spend is shown read-only for audit."
            if self.config.free_only
            else "SplitKeyRoleRouter is status-only and NOT called by Engine.review() (AIRouter handles specialist calls)"
        )
        free_only_enforced = bool(self.config.free_only)
        specialists_tier = "free_tier" if spec_route.tier == "FREE" else (
            "paid_allowed" if spec_route.tier == "PAID" else "deterministic"
        )
        if providers is not None and not self.config.paid_api_key and store is not None and hasattr(providers, "key_entries"):
            paid_entries = providers.key_entries(store, "gemini", tier="paid", role="main_agent")
            free_entries = providers.key_entries(store, "gemini", tier="free")
            if paid_entries:
                caps = [float(e["monthly_cap_inr"]) for e in paid_entries if float(e.get("monthly_cap_inr") or 0) > 0]
                cap_inr = min(caps) if caps else 950.0
                paid_key_configured = True
                free_key_configured = bool(free_entries)
                paid_monthly_cap_inr = cap_inr
                paid_daily_cap_inr = cap_inr
                if free_only_enforced:
                    paid_budget_locked = True
                    paid_budget_lock_reason = "free_only_enforced"
                    main_brain_tier = "free" if free_key_configured else "deterministic"
                    main_brain_model = self.config.specialist_model if free_key_configured else "deterministic_fallback"
                    specialists_tier = "free_tier" if free_key_configured else "deterministic"
                    active_in_engine_review = False
                    status_only = True
                    note = "FREE_ONLY enforced: DPAPI paid Gemini key is blocked at the final routing boundary; historical spend preserved read-only."
                else:
                    paid_budget_locked = float(spend["monthly_inr"]) >= cap_inr
                    paid_budget_lock_reason = "monthly_cap_reached" if paid_budget_locked else None
                    main_brain_tier = "free" if paid_budget_locked else "paid_tier_1"
                    main_brain_model = "gemini-3.5-flash" if not paid_budget_locked else self.config.specialist_model
                    active_in_engine_review = True
                    status_only = False
                    note = "DPAPI pool paid Gemini key is isolated strictly to Main Agent roles with monthly INR cap enforcement."
        elif free_only_enforced:
            paid_budget_locked = True
            paid_budget_lock_reason = "free_only_enforced"
            if main_brain_tier == "paid_tier_1":
                main_brain_tier = "free" if free_key_configured else "deterministic"
                main_brain_model = self.config.specialist_model if free_key_configured else "deterministic_fallback"
        if free_only_enforced and specialists_tier == "deterministic" and store is not None:
            try:
                from backend.learning.provider_discovery import discover_free_learning_providers
                with store.connect() as conn:
                    disc = discover_free_learning_providers(conn)
                if disc.get("eligible"):
                    specialists_tier = "free_tier"
                    if main_brain_tier == "deterministic":
                        main_brain_tier = "free"
                        main_brain_model = disc["eligible"][0]["model"]
            except Exception:
                pass
        paid_cap_reached = bool(
            (paid_monthly_cap_inr > 0 and float(spend["monthly_inr"]) >= paid_monthly_cap_inr)
            or (paid_daily_cap_inr > 0 and float(spend["daily_inr"]) >= paid_daily_cap_inr)
            or (not free_only_enforced and paid_budget_locked)
        )
        return {
            "active_in_engine_review": active_in_engine_review,
            "status_only": status_only,
            "note": note,
            "free_only_enforced": free_only_enforced,
            "paid_cap_reached": paid_cap_reached,
            "main_brain_tier": main_brain_tier,
            "main_brain_model": main_brain_model,
            "specialists_tier": specialists_tier,
            "specialists_model": spec_route.model,
            "specialist_fallback_model": self.config.specialist_fallback_model,
            "allow_paid_specialists": False if free_only_enforced else self.config.allow_paid_specialists,
            "paid_key_configured": paid_key_configured,
            "free_key_configured": free_key_configured,
            "shared_key_warning": self.config.shared_key_warning,
            "grounding_enabled": False,
            "thinking_level": self.config.thinking_level,
            "free_max_concurrency": self.config.free_max_concurrency,
            "paid_max_output_tokens": self.config.paid_max_output_tokens,
            "usd_inr_rate": self.config.usd_to_inr,
            "pricing_day_ist": spend["day_ist"],
            "pricing_day_utc": spend["day_utc"],
            "usage_table": PAID_USAGE_TABLE,
            "usage_currency": "INR",
            "pricing_input_usd_per_m": rate_in,
            "pricing_output_usd_per_m": rate_out,
            "paid_daily_inr": spend["daily_inr"],
            "paid_monthly_inr": spend["monthly_inr"],
            "historical_paid_daily_inr": spend["daily_inr"],
            "historical_paid_monthly_inr": spend["monthly_inr"],
            "paid_daily_cap_inr": paid_daily_cap_inr,
            "paid_monthly_cap_inr": paid_monthly_cap_inr,
            "paid_budget_locked": paid_budget_locked,
            "paid_budget_lock_reason": paid_budget_lock_reason,
            "free_retry_count": self.free_retry_count,
            "free_fallback_model_count": self.free_fallback_model_count,
            "free_degraded_count": self.free_degraded_count,
            "paid_fallback_count": self.paid_fallback_count,
        }
