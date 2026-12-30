"""Capability-aware, strictly FREE_ONLY AI invoker adapter for distributed learning.

Safety invariants:
- Unconditionally enforces FREE_ONLY at the final routing boundary.
- Rejects any paid, unverified, or non-free provider/model with PermissionError.
- Never reads or invokes DPAPI paid keys; always passes key_tier="free".
- Executes async HTTP inside a dedicated worker-thread event loop so the FastAPI
  event loop is never blocked.
"""

from __future__ import annotations

import asyncio
import json
import re
from time import perf_counter
from typing import Any, Callable

from backend.ai_providers import ProviderConfig, Providers, config_for, is_free_only_enforced
from backend.learning.provider_discovery import assert_verified_free_profile
from backend.learning.scheduler import assert_free_provider_only

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)

_TASK_PROMPTS: dict[str, str] = {
    "EVALUATE_PREDICTIONS": (
        "Analyze specialist prediction accuracy and calibration metrics. "
        "Return strict JSON with keys: summary (str), calibration_note (str), weaknesses (list[str]), "
        "recommendations (list[str]). Never promise profitability or propose authorizing live trades."
    ),
    "STRATEGY_CONDITIONS": (
        "Analyze strategy win-rates, MFE/MAE, and net return distributions. "
        "Return strict JSON with keys: summary (str), favorable_conditions (list[str]), "
        "adverse_conditions (list[str]), caution_notes (list[str])."
    ),
    "MISSED_OPPORTUNITIES": (
        "Analyze rejected or expired candidates that produced positive net returns. "
        "Return strict JSON with keys: summary (str), missed_patterns (list[str]), "
        "hypotheses_to_test (list[str]). Never suggest removing safety gates."
    ),
    "FALSE_SIGNALS": (
        "Analyze false-positive and false-negative signal statistics. "
        "Return strict JSON with keys: summary (str), failure_modes (list[str]), "
        "filter_hypotheses (list[str])."
    ),
    "REGIME_PERFORMANCE": (
        "Analyze performance across market regimes. "
        "Return strict JSON with keys: summary (str), weak_regimes (list[str]), "
        "strong_regimes (list[str]), caution_notes (list[str])."
    ),
    "CANDIDATE_LESSONS": (
        "Propose concise, testable advisory lesson candidates grounded strictly in the provided data. "
        "Return strict JSON with keys: summary (str), candidate_lessons (list[dict] with "
        "pattern_key, horizon, lesson_text). Never claim profitability or override risk controls."
    ),
    "CHALLENGE_LESSONS": (
        "Independently challenge the provided candidate learning findings. Look for small-sample noise, "
        "regime dependence, cost drag, survivorship bias, or overclaiming. "
        "Return strict JSON with keys: verdict (one of AGREE, CAUTION, CONFLICT), summary (str), "
        "challenges (list[str]), conflicting_points (list[str])."
    ),
    "MAIN_BRAIN_RECOMMENDATIONS": (
        "Synthesize untrusted advisory observations for Main Brain offline review. "
        "Return strict JSON with keys: summary (str), advisory_notes (list[str]), "
        "risk_reminders (list[str]). Never authorize strategies or alter risk limits."
    ),
}

_DEFAULT_PROMPT = (
    "Analyze the provided NEXUS PRO learning evidence strictly from supplied data. "
    "Return a concise strict JSON object with keys: summary (str), findings (list[str]), cautions (list[str])."
)


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("Empty AI learning response")
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass
    fence = _JSON_FENCE_RE.search(text)
    if fence:
        parsed = json.loads(fence.group(1))
        if isinstance(parsed, dict):
            return parsed
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        parsed = json.loads(text[start : end + 1])
        if isinstance(parsed, dict):
            return parsed
    raise ValueError("AI learning response did not contain a valid JSON object")


def _extract_content_and_usage(data: dict[str, Any]) -> tuple[str, int, int]:
    choices = data.get("choices")
    if isinstance(choices, list) and choices:
        message = (choices[0] or {}).get("message") or {}
        content = message.get("content")
        if isinstance(content, list):
            text = "".join(
                part.get("text", "")
                for part in content
                if isinstance(part, dict) and part.get("type") in (None, "text") and isinstance(part.get("text"), str)
            )
        else:
            text = content if isinstance(content, str) else ""
    else:
        text = ""
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    tokens_in = int(usage.get("prompt_tokens") or 0)
    tokens_out = int(usage.get("completion_tokens") or 0)
    return text, max(0, tokens_in), max(0, tokens_out)


def _run_coro_sync(coro):
    """Run an async coroutine safely on a worker thread (creates a fresh event loop)."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    # Fallback if somehow called inside an already-running loop: run in a helper thread.
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=1) as ex:
        return ex.submit(asyncio.run, coro).result()


def _sanitize_payload(payload: dict[str, Any], *, max_chars: int = 4500) -> str:
    raw = json.dumps(payload or {}, ensure_ascii=True, separators=(",", ":"), default=str)
    if len(raw) <= max_chars:
        return raw
    trimmed = dict(payload or {})
    trimmed.pop("by_symbol", None)
    raw = json.dumps(trimmed, ensure_ascii=True, separators=(",", ":"), default=str)
    return raw[:max_chars]


def build_free_only_ai_invoker(
    store,
    *,
    providers: Providers | None = None,
    ai_router: Any = None,
    timeout: int = 20,
    max_tokens: int = 450,
) -> Callable[[dict[str, Any], str, dict[str, Any]], dict[str, Any]]:
    """Build a synchronous FREE_ONLY ai_invoke callback for distributed learning."""
    pm = providers if providers is not None else getattr(ai_router, "providers", None)
    if pm is None:
        pm = Providers()

    def _invoke(chosen: dict[str, Any], task_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not is_free_only_enforced(store):
            raise PermissionError("FREE_ONLY policy must remain enforced for learning AI calls")
        provider = str(chosen.get("provider") or "").strip().lower()
        model = str(chosen.get("model") or "").strip()
        tier = str(chosen.get("tier") or "").strip().lower()
        assert_free_provider_only(provider)
        assert_verified_free_profile(
            chosen.get("raw_profile")
            or {
                "provider": provider,
                "model": model,
                "enabled": chosen.get("enabled", True),
                "tier": tier,
                "input_rate": chosen.get("input_rate", 0.0),
                "output_rate": chosen.get("output_rate", 0.0),
            }
        )
        if tier != "free":
            raise PermissionError(f"Non-free tier {tier!r} blocked for learning AI call")
        if "paid" in provider or "paid" in model.lower():
            raise PermissionError(f"Paid provider/model {provider}/{model} blocked for learning AI call")

        cfg = config_for(store, provider) if store is not None else ProviderConfig(enabled=True, model=model)
        eff_model = model.removeprefix("models/") if provider == "gemini" else model
        req_cfg = cfg.model_copy(
            update={
                "enabled": True,
                "model": eff_model,
                "timeout": max(5, min(60, int(timeout))),
                "input_usd_per_million": 0.0,
                "output_usd_per_million": 0.0,
            }
        )
        system_prompt = _TASK_PROMPTS.get(str(task_type or "").upper(), _DEFAULT_PROMPT)
        user_body = _sanitize_payload(payload)
        body: dict[str, Any] = {
            "model": eff_model,
            "max_tokens": max(128, min(900, int(max_tokens))),
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_body},
            ],
        }
        if chosen.get("json_mode", True) and provider in ("gemini", "groq", "openai", "compatible"):
            body["response_format"] = {"type": "json_object"}
        if provider == "gemini" and eff_model.startswith("gemini-3.") and "-lite" not in eff_model:
            body["reasoning_effort"] = "low"

        t0 = perf_counter()
        data = _run_coro_sync(
            pm.request(
                provider,
                req_cfg,
                "/chat/completions",
                body,
                store=store,
                key_tier="free",
                role="learning",
            )
        )
        latency_ms = round((perf_counter() - t0) * 1000.0, 2)
        raw_text, tokens_in, tokens_out = _extract_content_and_usage(data)
        findings = _extract_json_object(raw_text)
        return {
            "findings": findings,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "latency_ms": latency_ms,
            "provider": provider,
            "model": model,
            "tier": "free",
        }

    return _invoke
