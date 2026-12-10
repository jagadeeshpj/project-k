from fastapi.testclient import TestClient
import pytest

from backend import app as server
from backend.ai_providers import ProviderConfig, ProviderError
from backend.ai_router import ModelProfile, RouterSettings
from backend.core import Store
from backend.engine import EngineConfig, save_engine


@pytest.mark.parametrize("registered,complex_role,reachable,expected", [
    (False, False, False, 0),
    (True, False, True, 1),
    (True, True, True, 1),
])
def test_readiness_checks_role_capability_and_local_model_inventory(tmp_path, monkeypatch, registered, complex_role, reachable, expected):
    store = Store(tmp_path / "router.db")
    monkeypatch.setattr(server, "store", store)
    profile = ModelProfile(provider="ollama", model="local-fixture", tier="free", complex=complex_role)
    store.set_setting("ai_router", RouterSettings(profiles=[profile] if registered else []).model_dump_json())
    store.set_setting("ai_provider:ollama", ProviderConfig(enabled=True).model_dump_json())

    async def inventory(*args, **kwargs):
        if not reachable:
            raise ProviderError("Ollama refused connection")
        return [{"name": "local-fixture", "size": 1000}]

    monkeypatch.setattr(server.providers, "installed_models", inventory)
    response = TestClient(server.app, base_url="http://127.0.0.1").get("/api/ai-router/readiness")
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    view = response.json()
    assert view["eligible_models"] == expected and view["ollama_reachable"] == reachable
    assert view["can_run_full_research"] == (expected > 0 and complex_role)
    if not complex_role:
        assert "Critical Review" in {agent["agent"] for agent in view["agents_blocked"]}


def test_readiness_counts_loopback_backup_and_authorized_cloud(tmp_path, monkeypatch):
    store = Store(tmp_path / "router.db")
    monkeypatch.setattr(server, "store", store)
    profiles = [ModelProfile(provider=provider, model="fixture-model", tier="free", complex=True)
                for provider in ("compatible", "groq")]
    store.set_setting("ai_router", RouterSettings(profiles=profiles).model_dump_json())
    store.set_setting("ai_provider:compatible", ProviderConfig(enabled=True, endpoint="http://127.0.0.1:1234/v1").model_dump_json())
    store.set_setting("ai_provider:groq", ProviderConfig(enabled=True, free_tier_confirmed=True).model_dump_json())
    credential = tmp_path / "present.dpapi"
    credential.touch()
    monkeypatch.setattr(server.providers, "secret", lambda _: type("Credential", (), {"path": credential})())

    async def offline(*args, **kwargs):
        raise ProviderError("Ollama unavailable")

    async def inventory(name, _config):
        assert name == "compatible"
        return ["fixture-model"]

    monkeypatch.setattr(server.providers, "installed_models", offline)
    monkeypatch.setattr(server.providers, "models", inventory)
    client = TestClient(server.app, base_url="http://127.0.0.1")
    local = client.get("/api/ai-router/readiness").json()
    assert local["can_run_full_research"] and local["eligible_models"] == 1 and local["local_inference_available"]
    monkeypatch.setattr(server.providers, "models", offline)
    save_engine(store, EngineConfig(allow_cloud_market_evidence=True, allow_cloud_research_review=True))
    cloud = client.get("/api/ai-router/readiness").json()
    assert cloud["can_run_full_research"] and cloud["eligible_models"] == 1 and not cloud["local_inference_available"]
