"""Route bounded, independently validated analyst requests to authorized models."""

import asyncio
from collections import defaultdict
from contextlib import asynccontextmanager
from dataclasses import dataclass
from json import dumps
import logging
from random import uniform
from time import monotonic, time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from backend.ai_providers import ENDPOINTS, ProviderError, config_for, is_free_only_enforced, load_rate_limits, local_inference
from backend.activity import SECRET, label, publish
from backend.lifecycle import active_session, day_key, entry_cutoff, settings_of
from backend.research_state import activity_key

# Default code order preserved for contract compatibility; runtime deployments demote Gemini via RouterSettings.priority
# (groq first, gemini behind local/compatible). Reduced cross-provider diversity is documented as a limitation.
PRIORITY = ("gemini", "groq", "openrouter", "ollama", "openai", "anthropic", "compatible")
log = logging.getLogger(__name__)
FREE_CLOUD = {"gemini", "groq", "openrouter"}
COMPLEX = {"Fundamental Research", "Critical Review"}
AGENTS = {"Momentum", "News", "Fundamental Research", "Quantitative", "Critical Review"}
MODEL_ID = r"^[a-zA-Z0-9][a-zA-Z0-9:._/\-@]{0,159}$"


class ModelProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: Literal["gemini", "groq", "openrouter", "ollama", "openai", "anthropic", "compatible"]
    model: str = Field(pattern=MODEL_ID)
    enabled: bool = True
    tier: Literal["unverified", "free", "paid"] = "unverified"
    complex: bool = False
    json_mode: bool = False
    context_tokens: int = Field(8192, ge=1024, le=4_000_000)
    daily_requests: int = Field(30, ge=1, le=10000)
    priority: int = Field(100, ge=1, le=999)
    input_rate: float = Field(0, ge=0, le=10000, allow_inf_nan=False)
    output_rate: float = Field(0, ge=0, le=10000, allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_cost(self):
        if self.provider == "gemini":
            self.model = self.model.removeprefix("models/")
        if not self.model or SECRET.search(self.model):
            raise ValueError("Enter a model identifier in the model field")
        if self.tier == "paid" and (self.input_rate <= 0 or self.output_rate <= 0 or self.provider == "ollama"):
            raise ValueError("Paid models need both positive token rates and a cloud provider")
        if self.tier == "free" and (self.input_rate or self.output_rate):
            raise ValueError("Free and local models must have zero token rates")
        if self.tier == "free" and self.provider not in FREE_CLOUD | {"ollama", "compatible"}:
            raise ValueError("This provider has no supported free tier")
        if self.tier == "free" and self.provider == "openrouter" and not self.model.endswith(":free"):
            raise ValueError("Select an explicit OpenRouter model with the :free suffix")
        return self


DEFAULT_PROFILES: tuple[ModelProfile, ...] = (
    ModelProfile(
        provider="openrouter",
        model="particle-ai/particle-1:free",
        enabled=False,
        tier="free",
        complex=True,
        json_mode=True,
        context_tokens=8192,
        daily_requests=50,
    ),
)


class RouterSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["free", "balanced", "quality"] = "free"
    automatic: bool = True
    paid_authorized: bool = False
    priority: list[str] = Field(default_factory=lambda: list(PRIORITY), max_length=7)
    providers_disabled: list[str] = Field(default_factory=list, max_length=7)
    profiles: list[ModelProfile] = Field(default_factory=list, max_length=50)
    preferences: dict[str, str] = Field(default_factory=dict, max_length=5)
    max_attempts: int = Field(4, ge=1, le=6)

    @model_validator(mode="after")
    def validate_routing(self):
        if sorted(self.priority) != sorted(PRIORITY) or not set(self.providers_disabled) <= set(PRIORITY):
            raise ValueError("Include every supported provider exactly once in the provider priority")
        keys = {profile.provider + "/" + profile.model for profile in self.profiles}
        if len(keys) != len(self.profiles):
            raise ValueError("Each provider/model pair must be unique")
        if not self.preferences.keys() <= AGENTS or not set(self.preferences.values()) <= keys:
            raise ValueError("Choose a registered model for each selected agent preference")
        return self


def settings_for(store):
    with store.connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key='ai_router'").fetchone()
    return RouterSettings.model_validate_json(row[0]) if row else RouterSettings()


def circuits(conn, *, prune_expired: bool = False, now: int | None = None):
    if prune_expired:
        ts = int(time() if now is None else now)
        # Keep recently expired rows so ranked() can mark retry_ready=True and probe recovered models;
        # prune only stale entries older than 24 hours.
        try:
            conn.execute("DELETE FROM ai_router_circuits WHERE blocked_until <= ?", (ts - 86400,))
        except Exception:
            pass
    return {(row["provider"], row["model"]): dict(row) for row in conn.execute("SELECT * FROM ai_router_circuits")}


CONTEXT_CEILING_TOKENS = 128_000
NEUTRAL_JSON_RELIABILITY = 0.75
NEUTRAL_LATENCY_SCORE = 0.5
NEUTRAL_HISTORICAL_ACCURACY = 0.5
LATENCY_HALF_SCORE_MS = 3500.0

COMPLEX_CAPABILITY_WEIGHTS = {
    "json_reliability": 0.25,
    "reasoning_quality": 0.25,
    "historical_accuracy": 0.20,
    "provider_health": 0.15,
    "context_capacity": 0.10,
    "latency_score": 0.05,
}
ROUTINE_CAPABILITY_WEIGHTS = {
    "json_reliability": 0.20,
    "latency_score": 0.25,
    "provider_health": 0.20,
    "reasoning_quality": 0.10,
    "historical_accuracy": 0.15,
    "context_capacity": 0.10,
}


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _load_attempt_stats(conn, day: str, now: int) -> dict[tuple[str, str], dict]:
    rows = conn.execute(
        """SELECT provider, model,
                  SUM(CASE WHEN day=? THEN 1 ELSE 0 END) AS issued,
                  COUNT(*) AS attempts,
                  SUM(CASE WHEN status='VALID' THEN 1 ELSE 0 END) AS valid,
                  SUM(CASE WHEN status='FAILED' THEN 1 ELSE 0 END) AS failed,
                  AVG(CASE WHEN status='VALID' THEN latency_ms END) AS latency,
                  AVG(CASE WHEN status='VALID' THEN 1.0 WHEN status='INVALID_OUTPUT' THEN 0.0 END) AS reliability
             FROM ai_router_attempts
            WHERE created>=?
            GROUP BY provider, model""",
        (day, now - 7 * 86400),
    ).fetchall()
    return {(row["provider"], row["model"]): dict(row) for row in rows}


def _load_historical_accuracy(conn) -> dict[tuple[str, str], tuple[float, int]]:
    """Aggregate resolved prediction accuracy per (provider, model).

    Gracefully returns an empty dict when learning_agent_predictions is missing or empty.
    """
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='learning_agent_predictions'"
    ).fetchone()
    if not exists:
        return {}
    cols = {row[1] for row in conn.execute("PRAGMA table_info(learning_agent_predictions)")}
    if {"provider", "model"} <= cols:
        rows = conn.execute(
            """SELECT id, provider, model, brier_score, risk_materialized
                 FROM learning_agent_predictions
                WHERE scored_at IS NOT NULL
                  AND COALESCE(abstain, 0) = 0
                  AND provider IS NOT NULL
                  AND model IS NOT NULL"""
        ).fetchall()
    else:
        has_rd = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='research_decisions'"
        ).fetchone()
        if not has_rd:
            return {}
        rows = conn.execute(
            """SELECT DISTINCT p.id, a.provider, a.model, p.brier_score, p.risk_materialized
                 FROM learning_agent_predictions p
                 JOIN research_decisions rd ON rd.decision_id = p.decision_id
                 JOIN ai_router_attempts a
                   ON a.work = rd.candidate AND a.agent = p.agent AND a.status = 'VALID'
                WHERE p.scored_at IS NOT NULL
                  AND COALESCE(p.abstain, 0) = 0"""
        ).fetchall()
    buckets: dict[tuple[str, str], list[float]] = defaultdict(list)
    for row in rows:
        provider, model, brier, risk_mat = row[1], row[2], row[3], row[4]
        if brier is not None:
            score = 1.0 - _clamp01(float(brier))
        elif risk_mat is not None:
            score = 1.0 if risk_mat else 0.0
        else:
            continue
        buckets[(str(provider), str(model))].append(score)
    return {key: (sum(vals) / len(vals), len(vals)) for key, vals in buckets.items() if vals}


def _compute_provider_health(
    provider: str,
    model: str,
    states: dict,
    rate_limits: dict,
    stats_row: dict | None,
    now: int,
) -> float:
    prov_state = states.get((provider, ""), {})
    model_state = states.get((provider, model), {})
    blocked_until = max(
        int(prov_state.get("blocked_until") or 0),
        int(model_state.get("blocked_until") or 0),
    )
    if blocked_until > now:
        return 0.0
    health = 1.0
    circuit_failures = int(prov_state.get("failures") or 0) + int(model_state.get("failures") or 0)
    if circuit_failures > 0:
        health -= min(0.5, 0.1 * circuit_failures)
    if stats_row is not None:
        attempts = int(stats_row.get("attempts") or 0)
        failed = int(stats_row.get("failed") or 0)
        if attempts > 0 and failed > 0:
            health = min(health, 1.0 - 0.4 * (failed / attempts))
    rl = rate_limits.get((provider, model))
    if rl:
        remaining = rl.get("remaining_requests")
        limit = rl.get("limit_requests")
        reset_at = rl.get("reset_requests_at")
        if (reset_at is None or reset_at > now) and remaining is not None:
            if remaining <= 0:
                return 0.0
            if limit and limit > 0:
                health = min(health, _clamp01(float(remaining) / float(limit)))
    return round(_clamp01(health), 4)


@dataclass(frozen=True)
class ModelCapabilityProfile:
    provider: str
    model: str
    json_reliability: float
    reasoning_quality: float
    latency_score: float
    context_capacity: float
    provider_health: float
    historical_accuracy: float
    composite_score: float
    attempts: int = 0
    labelled_predictions: int = 0

    def to_dict(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "model": self.model,
            "json_reliability": self.json_reliability,
            "reasoning_quality": self.reasoning_quality,
            "latency_score": self.latency_score,
            "context_capacity": self.context_capacity,
            "provider_health": self.provider_health,
            "historical_accuracy": self.historical_accuracy,
            "composite_score": self.composite_score,
            "attempts": self.attempts,
            "labelled_predictions": self.labelled_predictions,
        }


@dataclass(frozen=True)
class Route:
    profile: ModelProfile
    config: object
    issued: int
    latency: float | None
    ratio: float | None
    retry_ready: bool
    capability: ModelCapabilityProfile | None = None


DEFAULT_PROVIDER_CONCURRENCY = {"gemini": 2, "groq": 1, "openrouter": 2}
DEFAULT_PROVIDER_PACING = {"gemini": 0.25, "groq": 3.0, "openrouter": 0.4}
DEFAULT_MODEL_PACING: dict[tuple[str, str], float] = {
    ("groq", "qwen/qwen3.8-27b"): 4.5,
    ("groq", "openai/gpt-oss-120b"): 4.5,
    ("groq", "openai/gpt-oss-20b"): 4.5,
    ("gemini", "gemma-4-26b-a4b-it"): 2.1,
    ("gemini", "gemma-4-31b-it"): 2.1,
}
DEFAULT_MODEL_RPM_CAPS: dict[tuple[str, str], int] = {
    ("groq", "qwen/qwen3.8-27b"): 12,
    ("groq", "openai/gpt-oss-120b"): 8,
    ("groq", "openai/gpt-oss-20b"): 8,
    ("gemini", "gemma-4-26b-a4b-it"): 30,
    ("gemini", "gemma-4-31b-it"): 30,
}
ROLE_MODEL_EXCLUSIONS: dict[str, set[tuple[str, str]]] = {
    "critical review": {("groq", "openai/gpt-oss-120b")},
}


def _cooldown_seconds(kind, status, count, retry_after=None, *, provider=None, model=None):
    """Return cooldown duration in seconds for a classified provider failure."""
    is_rate_limit = kind == "rate_limit" or status == 429
    if retry_after is not None and not is_rate_limit:
        return min(86400, max(1, int(retry_after)))
    if kind == "auth" or status in (401, 403):
        return None  # sentinel handled as permanent block
    if kind == "billing" or status == 402:
        return 900
    if is_rate_limit:
        if provider == "groq" and model == "qwen/qwen3.8-27b":
            backoff = round(min(180, 20 * 2 ** min(max(count - 1, 0), 4)) + uniform(0, 2))
        else:
            backoff = round(min(600, 15 * 2 ** min(max(count - 1, 0), 6)) + uniform(0, 3))
        if retry_after is not None:
            if count <= 1:
                return min(86400, max(1, int(retry_after)))
            return min(86400, max(int(retry_after), backoff))
        return backoff
    if kind == "reasoning_truncated":
        # Deterministic budget mismatch on this model: short probe once, then quarantine.
        return 300 if count == 1 else 86400
    if kind == "not_found" or status == 404:
        return 300 if count == 1 else 86400
    if kind == "invalid_request" or status == 400:
        if count == 1:
            return 120
        if count == 2:
            return 900
        return 86400
    if kind == "invalid_schema" or status == 422:
        if count == 1:
            return 60
        if count == 2:
            return 300
        return 3600
    if kind == "invalid_response":
        if count == 1:
            return 120
        if count == 2:
            return 600
        return 86400
    # transient / 5xx / network timeout
    return round(min(300, 5 * 2 ** min(max(count - 1, 0), 6)) + uniform(0, 2))


class AIRouter:
    def __init__(self, providers, *, provider_concurrency=None, pacing_seconds=None,
                 model_pacing_seconds=None, model_rpm_caps=None):
        self.providers = providers
        self.assignments = {}
        self.inflight = {}
        self._concurrency = {**DEFAULT_PROVIDER_CONCURRENCY, **(provider_concurrency or {})}
        self._pacing = {**DEFAULT_PROVIDER_PACING, **(pacing_seconds or {})}
        self._model_pacing = {**DEFAULT_MODEL_PACING, **(model_pacing_seconds or {})}
        self._model_rpm_caps = {**DEFAULT_MODEL_RPM_CAPS, **(model_rpm_caps or {})}
        self.provider_slots = {}
        self._pace_locks = defaultdict(asyncio.Lock)
        self._next_dispatch = {}
        self._model_pace_locks = defaultdict(asyncio.Lock)
        self._next_model_dispatch = {}
        self._active_by_provider = defaultdict(int)
        self.local_slot = asyncio.Condition()
        self.local_model = None
        self.local_active = 0

    def _slot_for(self, provider, key_count=1):
        target = min(6, max(1, int(self._concurrency.get(provider, 2))) * max(1, int(key_count)))
        slot = self.provider_slots.get(provider)
        if slot is None or getattr(self, "_slot_limits", {}).get(provider) != target:
            slot = asyncio.Semaphore(target)
            self.provider_slots[provider] = slot
            if not hasattr(self, "_slot_limits"):
                self._slot_limits = {}
            self._slot_limits[provider] = target
        return slot

    async def _pace(self, provider, model=None):
        interval = float(self._pacing.get(provider, 0.0))
        model_interval = float(self._model_pacing.get((provider, model), 0.0)) if model else 0.0
        extra_wait = 0.0
        if model:
            rl = getattr(self.providers, "rate_limits", {}).get((provider, model))
            if rl and rl.get("remaining_tokens") is not None and rl["remaining_tokens"] < 1500:
                rst = (rl.get("reset_tokens_at") or 0.0) - time()
                if rst > 0:
                    extra_wait = min(5.0, rst)
        if model_interval > 0:
            async with self._model_pace_locks[(provider, model)]:
                now = monotonic()
                scheduled = max(now, self._next_model_dispatch.get((provider, model), 0.0))
                self._next_model_dispatch[(provider, model)] = scheduled + model_interval
                model_wait = max(scheduled - now, extra_wait)
            if model_wait > 0:
                await asyncio.sleep(model_wait)
            extra_wait = 0.0
        if interval <= 0 and extra_wait <= 0:
            return
        async with self._pace_locks[provider]:
            now = monotonic()
            scheduled = max(now, self._next_dispatch.get(provider, 0.0))
            self._next_dispatch[provider] = scheduled + max(interval, 0.0)
            wait = max(scheduled - now, extra_wait)
        if wait > 0:
            await asyncio.sleep(wait)

    @asynccontextmanager
    async def local_gate(self, model, limit):
        async with self.local_slot:
            await self.local_slot.wait_for(lambda: self.local_active == 0 or
                                           self.local_model == model and self.local_active < limit)
            self.local_active += 1
            self.local_model = model
        try:
            yield
        finally:
            async with self.local_slot:
                self.local_active -= 1
                self.local_slot.notify_all()

    def _effective_rate_limits(self, store, now: int) -> dict:
        effective_rl = {**load_rate_limits(store, now)}
        live_rl = getattr(self.providers, "rate_limits", {})
        for key, snap in live_rl.items():
            prev = effective_rl.get(key)
            if prev is None or (snap.get("observed_at") or 0) >= (prev.get("observed_at") or 0):
                effective_rl[key] = snap
        return effective_rl

    def _build_capability_profile(
        self,
        profile: ModelProfile,
        *,
        agent: str | None,
        states: dict,
        rate_limits: dict,
        stats: dict,
        hist_accuracy: dict[tuple[str, str], tuple[float, int]],
        now: int,
    ) -> ModelCapabilityProfile:
        key = (profile.provider, profile.model)
        row = stats.get(key)
        row_dict = dict(row) if row is not None and not isinstance(row, dict) else row
        attempts = int((row_dict or {}).get("attempts") or 0)
        reliability = (row_dict or {}).get("reliability")
        latency = (row_dict or {}).get("latency")
        if latency is None and row_dict is not None:
            latency = row_dict.get("latency_ms")

        json_reliability = _clamp01(float(reliability)) if reliability is not None else NEUTRAL_JSON_RELIABILITY
        context_capacity = _clamp01(profile.context_tokens / CONTEXT_CEILING_TOKENS)
        reasoning_quality = _clamp01(
            0.35
            + (0.35 if profile.complex else 0.0)
            + (0.15 if profile.json_mode else 0.0)
            + (0.15 * context_capacity)
        )
        if latency is None:
            latency_score = NEUTRAL_LATENCY_SCORE
        else:
            latency_score = _clamp01(1.0 / (1.0 + max(0.0, float(latency)) / LATENCY_HALF_SCORE_MS))
        provider_health = _compute_provider_health(
            profile.provider, profile.model, states, rate_limits, row_dict, now
        )
        hist_entry = hist_accuracy.get(key)
        if hist_entry is not None:
            historical_accuracy, labelled_predictions = _clamp01(hist_entry[0]), int(hist_entry[1])
        else:
            historical_accuracy, labelled_predictions = NEUTRAL_HISTORICAL_ACCURACY, 0

        weights = COMPLEX_CAPABILITY_WEIGHTS if agent in COMPLEX else ROUTINE_CAPABILITY_WEIGHTS
        composite = _clamp01(
            weights["json_reliability"] * json_reliability
            + weights["reasoning_quality"] * reasoning_quality
            + weights["latency_score"] * latency_score
            + weights["context_capacity"] * context_capacity
            + weights["provider_health"] * provider_health
            + weights["historical_accuracy"] * historical_accuracy
        )
        return ModelCapabilityProfile(
            provider=profile.provider,
            model=profile.model,
            json_reliability=round(json_reliability, 4),
            reasoning_quality=round(reasoning_quality, 4),
            latency_score=round(latency_score, 4),
            context_capacity=round(context_capacity, 4),
            provider_health=round(provider_health, 4),
            historical_accuracy=round(historical_accuracy, 4),
            composite_score=round(composite, 4),
            attempts=attempts,
            labelled_predictions=labelled_predictions,
        )

    def capability_profile(
        self,
        store,
        profile: ModelProfile,
        *,
        agent=None,
        states=None,
        rate_limits=None,
        stats=None,
        now=None,
    ) -> ModelCapabilityProfile:
        now_i = int(time() if now is None else now)
        day = day_key(now_i)
        with store.connect() as conn:
            eff_states = circuits(conn) if states is None else states
            eff_stats = _load_attempt_stats(conn, day, now_i) if stats is None else stats
            hist_accuracy = _load_historical_accuracy(conn)
        eff_rl = self._effective_rate_limits(store, now_i) if rate_limits is None else rate_limits
        return self._build_capability_profile(
            profile,
            agent=agent,
            states=eff_states,
            rate_limits=eff_rl,
            stats=eff_stats,
            hist_accuracy=hist_accuracy,
            now=now_i,
        )

    def ranked(self, store, agent, inbound, *, session=None, policy=None, preferred=None, exclude=None, diagnostic=False, only=None,
               local_only=False, rejections=None, external_inbound=None, free_backup_only=False):
        config = settings_for(store)
        effective = policy or (settings_of(session) if session else None)
        day = day_key()
        now = int(time())
        complex_task = agent in COMPLEX
        agent_norm = str(agent or "").strip().lower().replace("_", " ")
        with store.connect() as conn:
            states = circuits(conn, prune_expired=True, now=now)
            stats = _load_attempt_stats(conn, day, now)
            hist_accuracy = _load_historical_accuracy(conn)
            rpm_counts = {(row["provider"], row["model"]): row["cnt"] for row in conn.execute(
                "SELECT provider,model,COUNT(*) AS cnt FROM ai_router_attempts WHERE created>=? GROUP BY provider,model",
                (now - 60,),
            )}
        preferred = config.preferences.get(agent) or preferred
        routes = []
        provider_configs = {name: config_for(store, name) for name in PRIORITY}
        provider_caps = {}
        for name, current_cfg in provider_configs.items():
            if local_inference(name, current_cfg):
                provider_caps[name] = max(1, int(current_cfg.concurrency or 1))
            else:
                kc = 1
                if hasattr(self.providers, "key_count"):
                    try:
                        kc = self.providers.key_count(store, name, tier="free")
                    except TypeError:
                        kc = self.providers.key_count(store, name)
                provider_caps[name] = min(6, max(1, int(self._concurrency.get(name, 2))) * max(1, int(kc or 1)))
        effective_rl = self._effective_rate_limits(store, now)
        for profile in config.profiles:
            provider, model = profile.provider, profile.model
            identifier = provider + "/" + model
            current = provider_configs[provider]
            local = local_inference(provider, current)
            payload_size = external_inbound if external_inbound is not None and not local else inbound
            if identifier == exclude or only and identifier != only:
                continue
            problem = None
            if not profile.enabled or not current.enabled or provider in config.providers_disabled:
                problem = "disabled by model or provider settings"
            elif local_only and not local:
                problem = "this evidence requires local inference"
            elif free_backup_only and not local and profile.tier != "free":
                problem = "independent research backup requires a free cloud profile"
            elif complex_task and not profile.complex:
                problem = "profile has no complex-analysis permission"
            elif profile.context_tokens < payload_size:
                problem = "profile context is too small for the projected evidence"
            elif not config.automatic and (not preferred or preferred != identifier) and not diagnostic:
                problem = "automatic selection is off and another model is preferred"
            elif profile.tier == "free" and provider in FREE_CLOUD and not current.free_tier_confirmed:
                problem = "provider account free tier is unconfirmed"
            elif profile.tier == "free" and provider == "compatible" and not local:
                problem = "only a loopback compatible endpoint can use a local free profile"
            elif local and (profile.input_rate or profile.output_rate):
                problem = "a loopback inference endpoint requires zero token rates"
            elif not diagnostic and agent_norm in ("main brain", "main_agent") and profile.tier != "paid":
                problem = "Main Brain is PAID ONLY and cannot use free models"
            elif not local and (profile.tier == "paid" or provider == "gemini_paid" or profile.input_rate > 0 or profile.output_rate > 0) and is_free_only_enforced(store):
                problem = "FREE_ONLY enforced: paid profiles are blocked"
            elif not local and profile.tier != "free" and not (profile.tier == "paid" and config.mode != "free"
                    and config.paid_authorized and effective and min(effective.ai_paid_usd, effective.ai_daily_usd,
                                                                   effective.ai_monthly_usd) > 0 and not diagnostic):
                problem = "tier or spending authorization is ineligible"
            if problem:
                if rejections is not None:
                    rejections.append((identifier, problem))
                continue
            state = max((states.get((provider, ""), {}).get("blocked_until", 0),
                         states.get((provider, model), {}).get("blocked_until", 0)))
            if state > now:
                if rejections is not None:
                    rejections.append((identifier, "provider or model is in cooldown"))
                continue
            rl = effective_rl.get((provider, model))
            if rl and rl.get("remaining_requests") == 0:
                reset_at = rl.get("reset_requests_at")
                if reset_at is None or reset_at > now:
                    if rejections is not None:
                        rejections.append((identifier, "provider rate-limit quota exhausted"))
                    continue
            if not diagnostic and not only and (provider, model) in ROLE_MODEL_EXCLUSIONS.get(agent_norm, ()):
                if rejections is not None:
                    rejections.append((identifier, "model excluded for this role due to schema reliability"))
                continue
            rpm_cap = self._model_rpm_caps.get((provider, model), 0)
            if rpm_cap > 0 and rpm_counts.get((provider, model), 0) >= rpm_cap:
                if rejections is not None:
                    rejections.append((identifier, "model local RPM cap reached"))
                continue
            metrics = stats.get((provider, model), {})
            issued, latency, ratio = (metrics[key] for key in ("issued", "latency", "reliability")) if metrics else (0, None, None)
            total = sum(item["issued"] for (name, _), item in stats.items() if name == provider)
            if issued >= profile.daily_requests or total >= current.daily_requests:
                if rejections is not None:
                    rejections.append((identifier, "daily request allowance reached"))
                continue
            current = current.model_copy(update={"input_usd_per_million": profile.input_rate, "output_usd_per_million": profile.output_rate})
            usage = self.providers.usage(store, provider)
            if (usage["daily_tokens"] + payload_size > current.daily_tokens or
                    usage["monthly_tokens"] + payload_size > current.monthly_tokens):
                if rejections is not None:
                    rejections.append((identifier, "configured token budget exceeded"))
                continue
            capability = self._build_capability_profile(
                profile,
                agent=agent,
                states=states,
                rate_limits=effective_rl,
                stats=stats,
                hist_accuracy=hist_accuracy,
                now=now,
            )
            routes.append(Route(profile, current, issued, latency, ratio, state > 0, capability))

        def rank(route):
            profile = route.profile
            identifier = profile.provider + "/" + profile.model
            latency = route.latency or 3500
            ratio = route.ratio if route.ratio is not None else .75
            cap_score = route.capability.composite_score if route.capability is not None else 0.0
            quality = (-round(cap_score, 6), -ratio, not profile.json_mode, -profile.context_tokens)
            tier = profile.tier == "paid"
            m = stats.get((profile.provider, profile.model), {})
            valid_n = int(m.get("valid") or 0)
            failed_n = int(m.get("failed") or 0)
            outcome_n = valid_n + failed_n
            degraded = (
                (route.ratio is not None and route.issued >= 5 and route.ratio < 0.75)
                or (outcome_n >= 5 and (valid_n / outcome_n) < 0.75)
            )
            if config.mode == "quality":
                return (identifier != preferred, degraded, profile.priority, *quality, latency, tier, config.priority.index(profile.provider), profile.model)
            # A verified, fast local routine model can conserve cloud quota while complex requests keep provider ordering.
            fast_local = not complex_task and profile.provider == "ollama" and route.latency is not None and latency < 1500 and ratio >= .9
            ordering = -1 if fast_local else config.priority.index(profile.provider)
            if config.automatic and not preferred:
                active = self._active_by_provider.get(profile.provider, 0)
                cap = provider_caps.get(profile.provider, 1)
                busy = (active >= cap, round(active / cap, 3))
            else:
                busy = (False, 0.0)
            per_model = quality if complex_task else (profile.complex, -round(cap_score, 6), latency, -ratio, not profile.json_mode)
            return (tier, identifier != preferred, degraded, busy, ordering, not route.retry_ready, profile.priority, *per_model,
                    route.issued / profile.daily_requests, profile.model)

        return sorted(routes, key=rank)

    def begin(self, store, route, agent, work):
        model = route.profile
        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            now = int(time())
            state = conn.execute("""SELECT MAX(blocked_until) FROM ai_router_circuits WHERE provider=? AND model IN ('',?)""",
                                 (model.provider, model.model)).fetchone()[0]
            if state and state > now:
                return None
            rpm_cap = self._model_rpm_caps.get((model.provider, model.model), 0)
            if rpm_cap > 0:
                recent_rpm = conn.execute(
                    "SELECT COUNT(*) FROM ai_router_attempts WHERE provider=? AND model=? AND created>=?",
                    (model.provider, model.model, now - 60),
                ).fetchone()[0]
                if recent_rpm >= rpm_cap:
                    return None
            day = day_key()
            total, issued = conn.execute("""SELECT COUNT(*),COALESCE(SUM(CASE WHEN model=? THEN 1 ELSE 0 END),0)
                                           FROM ai_router_attempts WHERE day=? AND provider=?""",
                                         (model.model, day, model.provider)).fetchone()
            if issued >= model.daily_requests or total >= route.config.daily_requests:
                return None
            return conn.execute("""INSERT INTO ai_router_attempts(created,day,provider,model,agent,work,status)
                                  VALUES(unixepoch(),?,?,?,?,?,'STARTED')""", (day, model.provider, model.model, agent, work)).lastrowid

    def finish(self, store, rowid, profile, result, latency, error=None, reason=None):
        now = int(time())
        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE ai_router_attempts SET status=?,reason=?,latency_ms=? WHERE id=?",
                         (result, str(error) if error else reason, latency, rowid))
            if result == "VALID":
                conn.execute("DELETE FROM ai_router_circuits WHERE provider=? AND model IN ('',?) AND blocked_until<=?",
                             (profile.provider, profile.model, now))
            if not error or result == "BUDGET_BLOCKED":
                return
            status = error.status
            kind = getattr(error, "kind", None)
            if not kind:
                if status in (401, 403):
                    kind = "auth"
                elif status == 402:
                    kind = "billing"
                elif status == 404:
                    kind = "not_found"
                elif status == 429:
                    kind = "rate_limit"
                elif status == 422:
                    kind = "invalid_schema"
                elif status == 400:
                    kind = "invalid_request"
                elif status is not None and status >= 500:
                    kind = "transient"
                else:
                    kind = "unknown"
            scoped = error.scope or ("provider" if status in (401, 402, 403)
                                     or (status == 429 and profile.provider == "openrouter") else "model")
            model = "" if scoped == "provider" else profile.model
            prior = conn.execute("SELECT failures FROM ai_router_circuits WHERE provider=? AND model=?",
                                 (profile.provider, model)).fetchone()
            count = 1 + (prior[0] if prior else 0)
            cooldown = _cooldown_seconds(kind, status, count, error.retry_after, provider=profile.provider, model=profile.model)
            until = 2147483647 if cooldown is None else now + cooldown
            conn.execute("INSERT OR REPLACE INTO ai_router_circuits VALUES(?,?,?,?,?)",
                         (profile.provider, model, count, until, str(error)))
            if (status == 429 or kind == "rate_limit") and profile.provider == "groq" and model != "":
                breather_s = max(20, min(120, 20 * count))
                if error.retry_after is not None:
                    breather_s = max(breather_s, min(120, int(error.retry_after)))
                prior_prov = conn.execute(
                    "SELECT failures, blocked_until FROM ai_router_circuits WHERE provider='groq' AND model=''"
                ).fetchone()
                prov_until = max(int(prior_prov[1]) if prior_prov else 0, now + breather_s)
                prov_count = 1 + (int(prior_prov[0]) if prior_prov else 0)
                conn.execute(
                    "INSERT OR REPLACE INTO ai_router_circuits VALUES(?,?,?,?,?)",
                    ("groq", "", prov_count, prov_until, str(error)),
                )
            if status == 429 or kind == "rate_limit":
                day = day_key(now)
                issued = conn.execute(
                    "SELECT COUNT(*) FROM ai_router_attempts WHERE day=? AND provider=? AND model=?",
                    (day, profile.provider, profile.model),
                ).fetchone()[0]
                if issued < profile.daily_requests:
                    log.warning(
                        "Upstream HTTP 429 before local daily quota exhausted: provider=%s model=%s issued=%d daily_requests=%d cooldown_s=%s",
                        profile.provider, profile.model, issued, profile.daily_requests, cooldown,
                    )

    async def complete(self, store, agent, prompt, evidence, validator, *, session_id=None, timeout=25,
                       preferred=None, work=None, diagnostic=False, exclude=None, only=None, max_tokens=400,
                       local_only=False, external=None, external_validator=None, prefer_local=False,
                       research_id=None, local_reason=None, output_schema=None, external_output_schema=None,
                       expect_json=True):
        session = active_session(store) if session_id else None
        policy = None
        key = activity_key(research_id, agent)
        scoped_key = (work, agent) if work else key
        if not diagnostic:
            self.assignments.pop(key, None)
            if work:
                self.assignments.pop(scoped_key, None)
        if research_id:
            from backend.research_state import configuration, research_window
            with store.connect() as conn:
                research = research_window(conn, research_id, int(time()))
            if not research:
                raise ProviderError("No active research request window")
            policy = configuration(research)
            remaining = research["expires"] - time()
        elif not diagnostic and (not session or session["id"] != session_id or session["state"] != "ACTIVE"):
            raise ProviderError("No active AI request window")
        else:
            remaining = entry_cutoff(session) - time() if session else timeout
        deadline = monotonic() + min(timeout, remaining)
        if remaining < 1:
            raise ProviderError("The authorized AI deadline has elapsed.")
        # Use a conservative byte count when provider-specific tokenization is unavailable.
        inbound = len((prompt + dumps(evidence, ensure_ascii=True, separators=(",", ":"))).encode()) + 128 + max_tokens
        external_inbound = (len((prompt + dumps(external, ensure_ascii=True, separators=(",", ":"))).encode()) + 128 + max_tokens
                            if external is not None else None)
        rejections = []
        routes = self.ranked(store, agent, inbound, session=session, policy=policy, preferred=preferred, exclude=exclude,
                             diagnostic=diagnostic, only=only, local_only=local_only, rejections=rejections,
                             external_inbound=external_inbound, free_backup_only=prefer_local)
        if prefer_local:
            routes.sort(key=lambda route: not local_inference(route.profile.provider, route.config))
        policy_settings = settings_for(store)
        limit = policy_settings.max_attempts
        last_problem = None
        last_route = None
        attempted = 0
        retry_ms = 0
        for index, route in enumerate(routes):
            window = deadline - monotonic()
            if window < 1 or attempted >= limit:
                break
            model = route.profile
            model_name = model.model.removeprefix("models/") if model.provider == "gemini" else model.model
            local = local_inference(model.provider, route.config)
            if not local and hasattr(self.providers, "key_count"):
                try:
                    kc = self.providers.key_count(store, model.provider, tier="free") if model.tier == "free" else self.providers.key_count(store, model.provider)
                except TypeError:
                    kc = self.providers.key_count(store, model.provider)
            else:
                kc = 1
            gate = self.local_gate(f"{model.provider}/{model.model}", route.config.concurrency) if local else self._slot_for(model.provider, key_count=kc)
            before = monotonic()
            request = None
            queue_ms = None
            projected = external is not None and not local
            allowance = min(window, max(window / 2, min(max(1.0, window - 3.0), 14.0))) if index + 1 < len(routes) and attempted + 1 < limit else window
            self._active_by_provider[model.provider] += 1
            try:
                async with asyncio.timeout(min(route.config.timeout, max(1, allowance))), gate:
                    queue_ms = round((monotonic() - before) * 1000)
                    if not local:
                        await self._pace(model.provider, model_name)
                    request = self.begin(store, route, agent, work)
                    if request is None:
                        continue
                    attempted += 1
                    if not diagnostic:
                        self.inflight[scoped_key] = {"provider": model.provider, "model": label(model.model), "started": time()}
                    if last_route and (session_id or research_id):
                        with store.connect() as conn:
                            publish(conn, "PROVIDER_SWITCHED", "providers", 1,
                                    f"{agent} switched from {last_route.provider} / {label(last_route.model)} to {model.provider} / {label(model.model)}.",
                                    {"agent": agent, "provider": model.provider, "model": label(model.model), "research_id": research_id}, session=session_id,
                                    dedupe=f"provider-switch:{request}")
                    body = external if projected else evidence
                    scope = {"research_id": research_id} if research_id else {"session_id": session_id}
                    if session_id and work:
                        scope["work"] = work
                    provider_started = monotonic()
                    raw = await self.providers.complete(store, model.provider, prompt, body, max_tokens, model_name,
                                                        agent=agent, model_config=route.config, json_mode=(model.json_mode and expect_json),
                                                        output_schema=external_output_schema if projected else output_schema, **scope)
                    try:
                        parse_started = monotonic()
                        check = external_validator if projected and external_validator else validator
                        result = check(raw)
                        parse_ms = round((monotonic() - parse_started) * 1000)
                    except (ValidationError, ValueError, ProviderError) as val_err:
                        detail = type(val_err).__name__
                        if isinstance(val_err, ValidationError):
                            locs = [f"{'.'.join(str(p) for p in e.get('loc', ()))}:{e.get('type', '')}" for e in val_err.errors(include_url=False)[:4]]
                            detail += "(" + ", ".join(locs) + ")"
                        elif isinstance(val_err, ProviderError):
                            detail += "(" + str(val_err)[:120] + ")"
                        log.warning("AI output schema rejected: agent=%s provider=%s model=%s err=%s", agent, model.provider, model.model, detail)
                        raise ProviderError("Model output failed the required evidence or JSON schema", 422,
                                            scope="model", kind="invalid_schema") from None
            except (ProviderError, TimeoutError) as error:
                retry_ms += round((monotonic() - before) * 1000)
                last_problem = error if isinstance(error, ProviderError) else ProviderError(
                    "Provider queue deadline elapsed" if queue_ms is None else "Provider response timed out", 504)
                last_route = model
                err_lower = str(last_problem).lower()
                is_local_budget = (
                    last_problem.status != 429
                    and getattr(last_problem, "kind", None) != "rate_limit"
                    and (
                        getattr(last_problem, "kind", None) in ("budget", "reservation")
                        or "budget" in err_lower
                        or "reservation" in err_lower
                    )
                )
                code = "INVALID_OUTPUT" if last_problem.status == 422 else "BUDGET_BLOCKED" if is_local_budget else "FAILED"
                if request:
                    self.finish(store, request, model, code, round((monotonic() - before) * 1000), last_problem)
                if (session_id or research_id) and (last_problem.status == 429 or code == "BUDGET_BLOCKED"):
                    with store.connect() as conn:
                        publish(conn, "QUOTA_EXHAUSTED", "providers", 2, f"{model.provider} reached a quota or spending limit.",
                                {"provider": model.provider, "research_id": research_id}, session=session_id,
                                dedupe=f"ai-quota:{session_id or research_id}:{model.provider}:{int(time())//60}")
                if is_local_budget:
                    break
                continue
            except asyncio.CancelledError:
                if request:
                    with store.connect() as conn:
                        conn.execute("UPDATE ai_router_attempts SET status='INTERRUPTED' WHERE id=?", (request,))
                raise
            finally:
                self._active_by_provider[model.provider] = max(0, self._active_by_provider[model.provider] - 1)
                if not diagnostic:
                    self.inflight.pop(scoped_key, None)
            elapsed = round((monotonic() - before) * 1000)
            reason = "Switched after: " + str(last_problem) if last_problem else "Highest-ranked eligible model"
            self.finish(store, request, model, "VALID", elapsed, reason=reason)
            selection = {"provider": model.provider, "model": model.model, "latency_ms": elapsed, "attempts": attempted,
                         "reason": reason, "profile": model.tier, "queue_ms": queue_ms, "parse_ms": parse_ms,
                         "provider_roundtrip_ms": round((parse_started - provider_started) * 1000), "retry_ms": retry_ms}
            if not diagnostic:
                self.assignments[scoped_key] = selection
                self.assignments[key] = selection
            return result, selection
        if not diagnostic:
            self.assignments.pop(scoped_key, None)
            if not work:
                self.assignments.pop(key, None)
        if session_id:
            with store.connect() as conn:
                publish(conn, "AI_UNAVAILABLE", "providers", 2, "An analyst had no eligible provider. Entry approval stayed incomplete.",
                        {"agent": agent}, session=session_id, dedupe=f"ai-unavailable:{session_id}:{int(time())//60}")
        if last_problem:
            raise last_problem
        if not policy_settings.profiles:
            problem = "No model profiles are registered. Add an eligible model in AI Router."
        elif not routes and rejections:
            problem = "No eligible model. " + ". ".join(f"{label(model)}: {reason}" for model, reason in rejections[:8]) + "."
        else:
            problem = "The model queue or quota could not supply an eligible route before the deadline."
        if local_only:
            problem += " " + (local_reason or "This evidence requires local inference.") + " Enable a capable Ollama or loopback-compatible model."
        raise ProviderError(problem)

    def status(self, store):
        now = int(time())
        day = day_key(now)
        config = settings_for(store)
        with store.connect() as conn:
            history = [dict(row) for row in conn.execute("SELECT * FROM ai_router_attempts ORDER BY id DESC LIMIT 50")]
            states = circuits(conn)
            cooldown = list(states.values())
            usage = [dict(row) for row in conn.execute("""SELECT provider,model,COUNT(*) AS requests,
                AVG(latency_ms) AS latency_ms FROM ai_router_attempts WHERE day=? GROUP BY provider,model""", (day,))]
            stats = _load_attempt_stats(conn, day, now)
            hist_accuracy = _load_historical_accuracy(conn)
        effective_rl = self._effective_rate_limits(store, now)
        cap_profiles = [
            self._build_capability_profile(
                profile,
                agent=None,
                states=states,
                rate_limits=effective_rl,
                stats=stats,
                hist_accuracy=hist_accuracy,
                now=now,
            )
            for profile in config.profiles
        ]
        capabilities = [cap.to_dict() for cap in cap_profiles]
        by_provider_caps: dict[str, list[ModelCapabilityProfile]] = defaultdict(list)
        for cap in cap_profiles:
            by_provider_caps[cap.provider].append(cap)
        provider_names = sorted(set(ENDPOINTS) | {p.provider for p in config.profiles} | {p for p, _ in states})
        provider_health_summary = {}
        for name in provider_names:
            prov_circuits = [row for (prov, _), row in states.items() if prov == name]
            active_cooldowns = sum(1 for row in prov_circuits if int(row.get("blocked_until") or 0) > now)
            expired_cooldowns = sum(1 for row in prov_circuits if 0 < int(row.get("blocked_until") or 0) <= now)
            failures = sum(int(row.get("failures") or 0) for row in prov_circuits)
            max_blocked_until = max((int(row.get("blocked_until") or 0) for row in prov_circuits), default=0)
            provider_cooldown_active = int(states.get((name, ""), {}).get("blocked_until") or 0) > now
            model_caps = by_provider_caps.get(name, [])
            if model_caps:
                health_score = round(sum(c.provider_health for c in model_caps) / len(model_caps), 4)
            elif active_cooldowns > 0:
                health_score = 0.0
            else:
                health_score = round(max(0.5, 1.0 - 0.1 * failures), 4)
            provider_health_summary[name] = {
                "active_cooldowns": active_cooldowns,
                "expired_cooldowns": expired_cooldowns,
                "failures": failures,
                "max_blocked_until": max_blocked_until,
                "in_cooldown": active_cooldowns > 0,
                "provider_cooldown_active": provider_cooldown_active,
                "health_score": health_score,
            }
        readiness = []
        if not config.profiles:
            readiness.append("No model profiles are registered. Discover models, then save an eligible profile.")
        local = {name for name in ("ollama", "compatible") if name not in config.providers_disabled
                 and (provider := config_for(store, name)).enabled and local_inference(name, provider)}
        if not any(profile.enabled and profile.provider in local and profile.complex for profile in config.profiles):
            readiness.append("Restricted specialist reviews require an enabled, complex-capable local model through Ollama or a loopback-compatible endpoint.")
        return {"settings": config, "history": history, "circuits": cooldown, "usage": usage, "readiness": readiness,
                "health": dict(self.providers.health),
                "assignments": {k: v for k, v in self.assignments.items() if isinstance(k, str)},
                "rate_limits": {f"{p}/{m}": v for (p, m), v in getattr(self.providers, "rate_limits", {}).items()},
                "providers": {name: self.providers.usage(store, name) for name in ENDPOINTS},
                "capabilities": capabilities,
                "provider_health_summary": provider_health_summary}
