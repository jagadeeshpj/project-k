import json
from time import time

from backend.ai_providers import ProviderConfig, _extract_ratelimit_headers, _parse_reset_duration
from backend.ai_router import AIRouter, ModelProfile, PRIORITY, RouterSettings
from backend.core import Store
from backend.engine import CriticalReview, ROLES


def test_parse_reset_duration_and_groq_headers():
    assert _parse_reset_duration("24h0m0s") == 86400.0
    assert _parse_reset_duration("19h55m12s") == 19 * 3600 + 55 * 60 + 12
    assert abs(_parse_reset_duration("787ms") - 0.787) < 1e-6
    assert _parse_reset_duration("") is None

    snap = _extract_ratelimit_headers({
        "x-ratelimit-limit-requests": "100",
        "x-ratelimit-remaining-requests": "0",
        "x-ratelimit-reset-requests": "24h0m0s",
        "x-ratelimit-limit-tokens": "8000",
        "x-ratelimit-remaining-tokens": "7895",
        "x-ratelimit-reset-tokens": "787ms",
    })
    assert snap is not None
    assert snap["limit_requests"] == 100
    assert snap["remaining_requests"] == 0
    assert snap["limit_tokens"] == 8000
    assert snap["remaining_tokens"] == 7895
    assert snap["reset_requests_at"] > time() + 86000


def test_default_priority_contains_all_providers():
    assert set(PRIORITY) == {"gemini", "groq", "openrouter", "ollama", "openai", "anthropic", "compatible"}
    assert len(PRIORITY) == 7


def test_router_skips_exhausted_model_from_ratelimit_headers(tmp_path):
    store = Store(tmp_path / "rl.db")
    for p in ("groq",):
        store.set_setting("ai_provider:" + p, ProviderConfig(
            enabled=True, free_tier_confirmed=True, daily_tokens=50000, daily_requests=200,
        ).model_dump_json())
    store.set_setting("ai_router", RouterSettings(profiles=[
        ModelProfile(provider="groq", model="openai/gpt-oss-120b", tier="free", complex=True),
        ModelProfile(provider="groq", model="openai/gpt-oss-20b", tier="free", complex=True),
    ]).model_dump_json())

    class FakeProviders:
        rate_limits = {
            ("groq", "openai/gpt-oss-120b"): {
                "remaining_requests": 0, "reset_requests_at": time() + 3600,
            },
            ("groq", "openai/gpt-oss-20b"): {
                "remaining_requests": 17, "reset_requests_at": time() + 3600,
            },
        }
        def usage(self, _store, _name):
            return {"daily_tokens": 0, "monthly_tokens": 0, "estimated_monthly_usd": 0.0}

    router = AIRouter(FakeProviders())
    rej = []
    routes = router.ranked(store, "Critical Review", 1024, rejections=rej)
    assert [r.profile.model for r in routes] == ["openai/gpt-oss-20b"]
    assert any("quota exhausted" in msg for _, msg in rej)


def test_critical_review_structured_fields_and_independence():
    prompt = ROLES["Critical Review"]
    assert "objections_checked" in prompt
    assert "unresolved_risks" in prompt
    assert "neutral approval" in prompt.lower()
    # Independence: prompt does not reference other specialists' votes
    assert "other specialists" not in prompt.lower()

    # Backwards-compatible Pydantic validation (existing outputs without new fields stay valid)
    old = CriticalReview.model_validate_json(json.dumps({
        "decision": "HOLD", "evidence": ["market"], "rationale": "x", "limitations": "y", "objections": []
    }))
    assert old.objections_checked == [] and old.unresolved_risks == []

    # New structured output validates cleanly
    new = CriticalReview.model_validate_json(json.dumps({
        "decision": "APPROVE", "evidence": ["market"], "rationale": "checked",
        "limitations": "snapshot", "objections": [],
        "objections_checked": ["stale data check", "pledge check"],
        "unresolved_risks": [],
    }))
    assert len(new.objections_checked) == 2 and new.unresolved_risks == []
