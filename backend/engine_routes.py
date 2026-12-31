import asyncio
import ctypes
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import threading
from time import monotonic, time
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from backend.ai_providers import ENDPOINTS, ProviderConfig, ProviderError, config_for, endpoint_for, extra_key_metadata, load_rate_limits, local_inference
from backend.ai_router import COMPLEX, RouterSettings, settings_for
from backend.decision_routes import is_legacy_synthetic_decision
from backend.engine import ROLES, EngineConfig, engine_config, local_evidence_required, save_engine
from backend.lifecycle import active_session
from backend.upstox_routes import localhost_settings

log = logging.getLogger(__name__)


class RouterProbe(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent: Literal["Momentum", "News", "Fundamental Research", "Quantitative", "Critical Review"] = "News"
    model: str | None = Field(None, max_length=185)
    skip_primary: bool = False


class DiagnosticReply(BaseModel):
    model_config = ConfigDict(extra="forbid")
    verdict: Literal["CHECKED"]
    references: list[Literal["test"]] = Field(min_length=1, max_length=1)


def local_resources(path):
    class Memory(ctypes.Structure):
        _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32)] + [
            (name, ctypes.c_uint64) for name in ("total", "available", "page", "page_available", "virtual", "virtual_available", "extended")]

    memory = Memory(length=ctypes.sizeof(Memory))
    measured = os.name == "nt" and ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(memory))
    gpus = []
    if os.name == "nt":
        try:
            response = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                "ConvertTo-Json -InputObject @((Get-CimInstance Win32_VideoController).Name) -Compress"],
                capture_output=True, timeout=3, creationflags=subprocess.CREATE_NO_WINDOW, check=True)
            gpus = [name for name in json.loads(response.stdout) if isinstance(name, str)]
        except (OSError, subprocess.SubprocessError, ValueError, TypeError):
            pass
    return {"logical_cpus": os.cpu_count(), "disk_free": shutil.disk_usage(Path(path).resolve().parent).free,
            "ram_total": memory.total if measured else None, "ram_available": memory.available if measured else None,
            "memory_load": memory.load if measured else None, "gpu_adapters": gpus}


ROUTE_CACHE_TTL_SECONDS = 2.0
READINESS_CACHE_TTL_SECONDS = ROUTE_CACHE_TTL_SECONDS


def _percentile(values, pct):
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, int(len(ordered) * pct))
    return round(ordered[idx])


def _ai_spend_usd(store) -> float:
    """Compute real USD AI spend excluding INR-denominated gemini_paid rows."""
    usage_usd = 0.0
    req_usd = 0.0
    try:
        with store.connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(CASE WHEN typeof(cost) IN ('integer','real') AND cost > 0 THEN cost ELSE 0.0 END), 0.0) "
                "FROM ai_usage WHERE provider != 'gemini_paid'"
            ).fetchone()
            usage_usd = float(row[0] or 0.0) if row else 0.0
            try:
                rrow = conn.execute(
                    "SELECT COALESCE(SUM(CASE WHEN typeof(estimated_microusd) IN ('integer','real') "
                    "AND estimated_microusd > 0 THEN estimated_microusd ELSE 0 END), 0) FROM ai_requests"
                ).fetchone()
                req_usd = float(rrow[0] or 0) / 1_000_000.0 if rrow else 0.0
            except Exception as exc:  # noqa: BLE001
                log.warning("ai_requests USD spend lookup failed: %s", exc)
    except Exception as exc:  # noqa: BLE001
        log.warning("ai_usage USD spend lookup failed: %s", exc)
    return round(max(usage_usd, req_usd), 4)


def _news_approvability(store, policy) -> dict:
    """Diagnose whether the News specialist can currently issue BUY approvals."""
    provider = policy.agent_providers.get("News", policy.provider)
    env_llm = (os.environ.get("NEXUS_LLM_ENABLED") or "").strip().lower()
    llm_off = (not policy.llm_enabled) or env_llm in {"0", "false", "no"}
    is_local = local_inference(provider, config_for(store, provider))
    verified_recent = 0
    try:
        now_ts = int(time())
        cut_72 = now_ts - 72 * 3600
        with store.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM news_items WHERE item_class IN ('exchange_filing', 'regulatory') "
                "AND published_at >= ? AND published_at <= ?",
                (cut_72, now_ts + 300),
            ).fetchone()
            verified_recent = int(row[0] or 0) if row else 0
    except Exception as exc:  # noqa: BLE001
        log.warning("news_approvability recent filing lookup failed: %s", exc)

    reasons: list[str] = []
    if llm_off:
        route_mode = "DETERMINISTIC"
        approvals_possible = verified_recent > 0
        if not approvals_possible:
            reasons.append("No recent verified exchange_filing or regulatory articles in last 72h")
    elif not is_local and getattr(policy, "allow_cloud_public_news", False):
        route_mode = "CLOUD_PUBLIC_NEWS"
        approvals_possible = bool(verified_recent > 0 or getattr(policy, "allow_no_news_neutral_pass", False))
        if not approvals_possible:
            reasons.append("No recent verified exchange_filing or regulatory articles in last 72h")
    elif not is_local:
        route_mode = "CLOUD_PROJECTED"
        approvals_possible = False
        reasons.append("Cloud projection strips headline/article text; News specialist cannot verify full article content for BUY approval")
    else:
        route_mode = "LOCAL"
        approvals_possible = verified_recent > 0
        if not approvals_possible:
            reasons.append("No recent verified exchange_filing or regulatory articles in last 72h")
    return {
        "approvals_possible": approvals_possible,
        "approvable": approvals_possible,
        "reasons": reasons,
        "route_mode": route_mode,
        "verified_articles_recent": verified_recent,
    }


def engine_router(engine, providers, current_store, ai_router):
    router = APIRouter(prefix="/api")
    cache_lock = threading.Lock()
    engine_cache = {"key": None, "expires": 0.0, "payload": None}
    readiness_cache = {"key": None, "expires": 0.0, "payload": None, "hits": 0, "misses": 0}
    metrics_cache: dict[tuple[str, str | None, bool], tuple[float, dict]] = {}

    def invalidate_caches():
        with cache_lock:
            engine_cache["key"] = None
            engine_cache["expires"] = 0.0
            engine_cache["payload"] = None
            readiness_cache["key"] = None
            readiness_cache["expires"] = 0.0
            readiness_cache["payload"] = None
            metrics_cache.clear()

    def invalidate_readiness():
        invalidate_caches()

    router.invalidate_caches = invalidate_caches

    @router.get("/engine")
    def engine_status(request: Request):
        localhost_settings(request)
        store = current_store()
        cache_key = str(store.path)
        now_m = monotonic()
        with cache_lock:
            if (engine_cache["key"] == cache_key and now_m < engine_cache["expires"]
                    and engine_cache["payload"] is not None):
                return JSONResponse(engine_cache["payload"], headers={"Cache-Control": "no-store"})
        payload = engine.status(store)
        with cache_lock:
            engine_cache["key"] = cache_key
            engine_cache["expires"] = monotonic() + ROUTE_CACHE_TTL_SECONDS
            engine_cache["payload"] = payload
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @router.put("/engine")
    def configure_engine(config: EngineConfig, request: Request):
        localhost_settings(request)
        try:
            save_engine(current_store(), config)
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        invalidate_caches()
        return engine.status(current_store())

    @router.get("/providers")
    def provider_list(request: Request):
        localhost_settings(request)
        store = current_store()
        return JSONResponse({name: {
            "settings": config_for(store, name).model_dump(), "default_endpoint": endpoint,
            "credential_saved": providers.secret(name).path.is_file(),
            "key_count": providers.key_count(store, name),
            "free_key_count": providers.key_count(store, name, tier="free"),
            "paid_key_count": providers.key_count(store, name, tier="paid"),
            "extra_keys": extra_key_metadata(store, name),
            "health": providers.health.get(name, {"status": "UNTESTED"}), "usage": providers.usage(store, name),
        } for name, endpoint in ENDPOINTS.items()}, headers={"Cache-Control": "no-store"})

    def verify_name(name):
        if name not in ENDPOINTS:
            raise HTTPException(404, "Unknown AI provider")

    @router.put("/providers/{name}", include_in_schema=False)
    async def provider_save(name: str, request: Request):
        localhost_settings(request)
        verify_name(name)
        if request.headers.get("content-type", "").partition(";")[0] != "application/json":
            raise HTTPException(415, "JSON is required")
        store = current_store()
        previous = config_for(store, name).model_dump()
        prior_endpoint = previous["endpoint"]
        try:
            buffer = bytearray()
            async for chunk in request.stream():
                buffer.extend(chunk)
                if len(buffer) > 16000:
                    raise ValueError
            body = json.loads(buffer)
            if not isinstance(body, dict):
                raise ValueError
            token = body.pop("token", "")
            if not isinstance(token, str):
                raise HTTPException(422, "Enter the API key as text")
            token = token.strip()
            if token and (len(token) > 4096 or not token.isascii() or any(ord(char) <= 32 for char in token)):
                raise HTTPException(422, "The API key must contain only printable ASCII characters with no spaces")
            defaults = ProviderConfig().model_dump()
            for field, value in body.items():
                if field in {"timeout", "daily_requests", "daily_tokens", "monthly_tokens", "input_usd_per_million", "output_usd_per_million", "concurrency"} and value in (None, ""):
                    value = defaults[field]
                previous[field] = value
            config = ProviderConfig.model_validate(previous)
            if config.enabled or config.endpoint:
                config.endpoint = endpoint_for(name, config)
            if name == "gemini":
                config.model = config.model.removeprefix("models/")
            if token and (token == config.model or token in config.endpoint):
                raise HTTPException(422, "Enter the credential only in the API key field")
        except ValidationError as error:
            fields = ProviderConfig.model_fields
            messages = [f"{entry['loc'][0].replace('_', ' ')}: {entry['msg']}" for entry in error.errors(include_input=False)
                        if entry["loc"] and entry["loc"][0] in fields]
            raise HTTPException(422, "; ".join(messages) or "Unrecognized provider setting") from None
        except ProviderError as error:
            raise HTTPException(422, str(error)) from None
        except (ValueError, TypeError):
            raise HTTPException(422, "Provider settings must be a JSON object within 16 KB") from None
        try:
            if token:
                providers.secret(name).save(token)
            with store.connect() as conn:
                conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)",
                             ("ai_provider:" + name, config.model_dump_json()))
                store.audit("provider_settings_applied", {"provider": name, "enabled": config.enabled}, conn)
                if token or config.endpoint != prior_endpoint:
                    conn.execute("DELETE FROM ai_router_circuits WHERE provider=?", (name,))
        except OSError:
            raise HTTPException(503, "Windows could not save the AI credential securely") from None
        if token or config.endpoint != prior_endpoint:
            providers.health.pop(name, None)
        return {"saved": True}

    @router.delete("/providers/{name}/credential")
    def provider_remove(name: str, request: Request):
        localhost_settings(request)
        verify_name(name)
        try:
            providers.secret(name).path.unlink(missing_ok=True)
        except OSError:
            raise HTTPException(503, "Windows could not remove the AI credential") from None
        current_store().audit("provider_credential_removed", {"provider": name})
        return {"removed": True}

    @router.post("/providers/{name}/keys", include_in_schema=False)
    async def provider_add_key(name: str, request: Request):
        localhost_settings(request)
        verify_name(name)
        if request.headers.get("content-type", "").partition(";")[0] != "application/json":
            raise HTTPException(415, "JSON is required")
        try:
            buffer = bytearray()
            async for chunk in request.stream():
                buffer.extend(chunk)
                if len(buffer) > 16000:
                    raise ValueError
            body = json.loads(buffer)
            if not isinstance(body, dict):
                raise ValueError
            token = body.get("token", "")
            label_val = body.get("label", "")
            endpoint_val = body.get("endpoint", "")
            model_val = body.get("model", "")
            tier_val = body.get("tier", "free")
            role_scope_val = body.get("role_scope")
            cap_val = body.get("monthly_cap_inr")
            if not isinstance(token, str) or not isinstance(label_val, str) or not isinstance(endpoint_val, str) or not isinstance(model_val, str):
                raise ValueError
            if not isinstance(tier_val, str) or (role_scope_val is not None and not isinstance(role_scope_val, str)):
                raise ValueError
        except (ValueError, TypeError):
            raise HTTPException(422, "Additional key payload must be a JSON object within 16 KB") from None
        store = current_store()
        try:
            result = providers.add_extra_key(
                store, name, token, label=label_val, endpoint=endpoint_val, model=model_val,
                tier=tier_val, role_scope=role_scope_val, monthly_cap_inr=cap_val,
            )
            with store.connect() as conn:
                conn.execute("DELETE FROM ai_router_circuits WHERE provider=?", (name,))
            store.audit("provider_extra_key_added", {
                "provider": name, "slot": result["slot"], "label": result["label"], "model": result["model"],
                "tier": result["tier"], "role_scope": result["role_scope"], "monthly_cap_inr": result["monthly_cap_inr"],
            })
        except ProviderError as error:
            raise HTTPException(error.status or 422, str(error)) from None
        except OSError:
            raise HTTPException(503, "Windows could not save the AI credential securely") from None
        return {"saved": True, **result}

    @router.patch("/providers/{name}/keys/{slot}")
    async def provider_update_key(name: str, slot: int, request: Request):
        localhost_settings(request)
        verify_name(name)
        if request.headers.get("content-type", "").partition(";")[0] != "application/json":
            raise HTTPException(415, "JSON is required")
        try:
            buffer = bytearray()
            async for chunk in request.stream():
                buffer.extend(chunk)
                if len(buffer) > 4096:
                    raise ValueError
            body = json.loads(buffer)
            if not isinstance(body, dict):
                raise ValueError
            label_val = body.get("label")
            model_val = body.get("model")
            tier_val = body.get("tier")
            role_scope_val = body.get("role_scope")
            cap_val = body.get("monthly_cap_inr")
            if (label_val is not None and not isinstance(label_val, str)) or (
                model_val is not None and not isinstance(model_val, str)
            ) or (
                tier_val is not None and not isinstance(tier_val, str)
            ) or (role_scope_val is not None and not isinstance(role_scope_val, str)):
                raise ValueError
        except (ValueError, TypeError):
            raise HTTPException(422, "Key update payload must be a JSON object within 4 KB") from None
        store = current_store()
        try:
            result = providers.update_extra_key(
                store, name, slot, label=label_val, model=model_val, tier=tier_val,
                role_scope=role_scope_val, monthly_cap_inr=cap_val,
            )
            with store.connect() as conn:
                conn.execute("DELETE FROM ai_router_circuits WHERE provider=?", (name,))
            store.audit("provider_extra_key_updated", {
                "provider": name, "slot": result["slot"], "label": result["label"], "model": result["model"],
                "tier": result["tier"], "role_scope": result["role_scope"], "monthly_cap_inr": result["monthly_cap_inr"],
            })
        except ProviderError as error:
            raise HTTPException(error.status or 422, str(error)) from None
        return {"updated": True, **result}

    @router.delete("/providers/{name}/keys/{slot}")
    def provider_remove_key(name: str, slot: int, request: Request):
        localhost_settings(request)
        verify_name(name)
        store = current_store()
        try:
            result = providers.remove_extra_key(store, name, slot)
            store.audit("provider_extra_key_removed", {"provider": name, "slot": slot})
        except ProviderError as error:
            raise HTTPException(error.status or 422, str(error)) from None
        except OSError:
            raise HTTPException(503, "Windows could not remove the AI credential") from None
        return result

    @router.post("/providers/{name}/test")
    async def provider_test(name: str, request: Request):
        localhost_settings(request)
        verify_name(name)
        try:
            catalog = await providers.catalog(name, config_for(current_store(), name), store=current_store())
        except ProviderError as error:
            raise HTTPException(502, str(error)) from None
        return {"models": [item["id"] for item in catalog], "catalog": catalog, "health": providers.health[name]}

    @router.get("/ai-router")
    def router_status(request: Request):
        localhost_settings(request)
        return ai_router.status(current_store())

    @router.get("/ai-router/readiness")
    async def router_readiness(request: Request):
        localhost_settings(request)
        store = current_store()
        with store.connect() as conn:
            cfg_rows = conn.execute(
                "SELECT key, value FROM settings WHERE key IN ('autonomous_engine', 'ai_router') OR key LIKE 'ai_provider:%' ORDER BY key"
            ).fetchall()
        store_key = (str(store.path), tuple((r[0], r[1]) for r in cfg_rows))
        now_m = monotonic()
        with cache_lock:
            if (readiness_cache["key"] == store_key and now_m < readiness_cache["expires"]
                    and readiness_cache["payload"] is not None):
                readiness_cache["hits"] += 1
                cached = dict(readiness_cache["payload"])
                return JSONResponse(cached, headers={"Cache-Control": "no-store"})
            readiness_cache["misses"] += 1

        config = settings_for(store)
        policy = engine_config(store)
        session = active_session(store)
        from backend.split_key_router import SplitKeyRoleRouter
        split_status = SplitKeyRoleRouter().status(store, providers=providers)
        spend_usd = _ai_spend_usd(store)
        news_app = _news_approvability(store, policy)

        installed = set()
        reachable = False
        ollama_cfg = config_for(store, "ollama")
        if ollama_cfg.enabled and "ollama" not in config.providers_disabled:
            try:
                async with asyncio.timeout(0.5):
                    models = await providers.installed_models(ollama_cfg, refresh=False)
                    installed = {row["name"] for row in models}
                    reachable = True
            except (TimeoutError, ProviderError):
                pass

        compatible = config_for(store, "compatible")
        local_backup = set()
        if compatible.enabled and local_inference("compatible", compatible) and "compatible" not in config.providers_disabled and any(
                profile.enabled and profile.provider == "compatible" for profile in config.profiles):
            try:
                async with asyncio.timeout(0.5):
                    local_backup = set(await providers.models("compatible", compatible))
            except (TimeoutError, ProviderError):
                pass

        blocked = []
        eligible = set()
        local = False
        for role in ROLES:
            local_only = local_evidence_required(policy, role, independent=True)
            provider = policy.agent_providers.get(role, policy.provider)
            preferred = policy.agent_models.get(role) or config_for(store, provider).model
            candidates = ai_router.ranked(store, role, 1024, session=session, local_only=local_only,
                                          preferred=f"{provider}/{preferred}" if preferred else None,
                                          free_backup_only=policy.research_cloud_backup)
            usable = []
            for route in candidates:
                profile = route.profile
                if profile.provider == "ollama" and profile.model not in installed:
                    continue
                if profile.provider == "compatible" and local_inference(profile.provider, route.config) and profile.model not in local_backup:
                    continue
                if profile.provider not in {"ollama", "compatible"} and not providers.secret(profile.provider).path.is_file():
                    continue
                model = (profile.provider, profile.model)
                usable.append(model)
                eligible.add(model)
                local = local or local_inference(profile.provider, route.config)
            if not usable:
                if local_only:
                    reason = "Requires local inference. Enable a capable Ollama or loopback-compatible model, or review the external evidence permissions."
                elif not config.profiles:
                    reason = "Register a model and confirm its provider and pricing eligibility."
                elif role in COMPLEX:
                    reason = "No complex route available. Do not move complex roles to non-complex models without approval."
                else:
                    reason = "No eligible route with available credentials, model capabilities and quota."
                blocked.append({"agent": role, "reason": reason})
        suggestion = ("Register a free Gemini or Groq profile for permitted cloud evidence. Enable Ollama and register a local model for restricted evidence."
                      if not config.profiles else "Check the listed specialist routes in AI Router." if blocked else
                      "All specialists have a configured route. Each run still checks evidence and provider responses.")
        from backend.ai_providers import is_free_only_enforced, is_main_brain_paid_enabled
        free_only = is_free_only_enforced(store)
        main_paid = is_main_brain_paid_enabled(store)
        has_paid_key = bool(providers.key_count(store, "gemini", tier="paid") > 0)
        paid_active = bool((not free_only or main_paid) and has_paid_key and not split_status.get("paid_cap_reached"))
        unified_spend = {
            "usd": round(float(spend_usd or 0.0), 4),
            "paid_daily_inr": round(float(split_status.get("paid_daily_inr") or 0.0), 4),
            "paid_monthly_inr": round(float(split_status.get("paid_monthly_inr") or 0.0), 4),
            "historical_paid_daily_inr": round(float(split_status.get("paid_daily_inr") or 0.0), 4),
            "historical_paid_monthly_inr": round(float(split_status.get("paid_monthly_inr") or 0.0), 4),
            "paid_monthly_cap_inr": round(float(split_status.get("paid_monthly_cap_inr") or 0.0), 2),
            "free_only_enforced": free_only,
            "main_brain_paid_enabled": main_paid,
            "paid_active": paid_active,
            "paid_provider": "gemini_paid" if paid_active else None,
        }
        payload = {"eligible_models": len(eligible), "registered_models": len(config.profiles),
                   "can_run_full_research": bool(eligible) and not blocked, "agents_blocked": blocked,
                   "suggestion": suggestion, "local_inference_available": local, "ollama_reachable": reachable,
                   "paid_cap_reached": bool(split_status.get("paid_cap_reached")),
                   "paid_budget_locked": bool(split_status.get("paid_cap_reached")) if free_only else bool(split_status["paid_budget_locked"]),
                   "shared_key_warning": split_status["shared_key_warning"],
                   "split_key_routing": split_status,
                   "ai_spend_usd": spend_usd,
                   "unified_spend": unified_spend,
                   "news_approvability": news_app}
        with cache_lock:
            readiness_cache["key"] = store_key
            readiness_cache["expires"] = monotonic() + READINESS_CACHE_TTL_SECONDS
            readiness_cache["payload"] = payload
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @router.put("/ai/main-brain-paid")
    def set_main_brain_paid(request: Request, body: dict):
        localhost_settings(request)
        if not isinstance(body, dict) or not isinstance(body.get("enabled"), bool):
            raise HTTPException(422, "Provide boolean field 'enabled'")
        enabled = bool(body["enabled"])
        store = current_store()
        with store.connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO settings(key,value) VALUES ('main_brain_paid_enabled',?)",
                ("true" if enabled else "false",),
            )
            store.audit("main_brain_paid_updated", {"enabled": enabled}, conn)
        with cache_lock:
            readiness_cache["key"] = None
            readiness_cache["expires"] = 0.0
            readiness_cache["payload"] = None
        paid_entries = [e for e in extra_key_metadata(store, "gemini") if e.get("tier") == "paid"]
        caps = [float(e["monthly_cap_inr"]) for e in paid_entries if float(e.get("monthly_cap_inr") or 0) > 0]
        return {
            "main_brain_paid_enabled": enabled,
            "paid_keys_configured": len(paid_entries),
            "monthly_cap_inr": min(caps) if caps else 0.0,
        }

    @router.get("/metrics/research")
    def research_metrics(request: Request, since: str | None = None, include_legacy: bool = False):
        localhost_settings(request)
        store = current_store()
        cache_key = (str(store.path), since, bool(include_legacy))
        now_m = monotonic()
        with cache_lock:
            entry = metrics_cache.get(cache_key)
            if entry is not None and now_m < entry[0]:
                return JSONResponse(entry[1], headers={"Cache-Control": "no-store"})
        policy = engine_config(store)
        with store.connect() as conn:
            rows = conn.execute("SELECT action, reports, created_at FROM decisions").fetchall()
            epoch_row = conn.execute("SELECT value FROM settings WHERE key='metrics_epoch'").fetchone()
            metrics_epoch = (since or (epoch_row[0] if epoch_row and epoch_row[0] else None) or "2026-12-22T06:12:00")
            news_sources_rows = []
            news_matching = {"total_items": 0, "matched_items": 0, "unmatched_items": 0,
                             "match_rate_pct": 0.0, "fresh_72h_items": 0, "stale_72h_items": 0,
                             "missing_or_null_dates": 0, "future_dated_items": 0}
            try:
                news_sources_rows = [
                    {"source": r[0], "enabled": bool(r[1]), "status": r[2], "last_ok_at": r[3], "newest_item_at": r[4]}
                    for r in conn.execute("SELECT source, enabled, status, last_ok_at, newest_item_at FROM news_feed_state ORDER BY source")
                ]
            except Exception as exc:  # noqa: BLE001
                log.warning("news_feed_state lookup failed in research_metrics: %s", exc)
            try:
                now_ts = int(time())
                cut_72 = now_ts - 72 * 3600
                tot_i = conn.execute("SELECT COUNT(*) FROM news_items").fetchone()[0]
                mat_i = conn.execute("SELECT COUNT(DISTINCT item_id) FROM news_item_issuers").fetchone()[0]
                null_d = conn.execute("SELECT COUNT(*) FROM news_items WHERE published_at IS NULL").fetchone()[0]
                fut_d = conn.execute("SELECT COUNT(*) FROM news_items WHERE published_at > ?", (now_ts + 300,)).fetchone()[0]
                fresh_i = conn.execute("SELECT COUNT(*) FROM news_items WHERE published_at >= ? AND published_at <= ?", (cut_72, now_ts + 300)).fetchone()[0]
                stale_i = conn.execute("SELECT COUNT(*) FROM news_items WHERE published_at < ?", (cut_72,)).fetchone()[0]
                news_matching = {
                    "total_items": tot_i,
                    "matched_items": mat_i,
                    "unmatched_items": max(0, tot_i - mat_i),
                    "match_rate_pct": round(mat_i / max(1, tot_i) * 100, 1),
                    "fresh_72h_items": fresh_i,
                    "stale_72h_items": stale_i,
                    "missing_or_null_dates": null_d,
                    "future_dated_items": fut_d,
                }
            except Exception as exc:  # noqa: BLE001
                log.warning("news_items matching stats failed in research_metrics: %s", exc)
        actions = {}
        role_stats = {}
        all_five_complete = 0
        legacy_excluded_count = 0
        e2e_parallel_ms = []
        e2e_total_ms = []
        v222_split = metrics_epoch
        split_stats = {"pre_v222": {"total": 0, "all_five_complete": 0, "news_incomplete": 0},
                       "post_v222": {"total": 0, "all_five_complete": 0, "news_incomplete": 0}}
        filtered_rows = []
        for row in rows:
            if not include_legacy and is_legacy_synthetic_decision({"reports": row[1]}):
                legacy_excluded_count += 1
                continue
            filtered_rows.append(row)
        total_decisions = len(filtered_rows)
        for action, raw_reports, created_at in filtered_rows:
            bucket = split_stats["post_v222"] if str(created_at or "") >= v222_split else split_stats["pre_v222"]
            bucket["total"] += 1
            actions[action] = actions.get(action, 0) + 1
            try:
                reps = json.loads(raw_reports) if isinstance(raw_reports, str) else raw_reports
            except (ValueError, TypeError):
                continue
            if not isinstance(reps, list):
                continue
            complete_roles = 0
            durations = []
            for rep in reps:
                if not isinstance(rep, dict):
                    continue
                ag = str(rep.get("agent") or "Unknown")
                st = role_stats.setdefault(ag, {"total": 0, "complete": 0, "incomplete": 0, "durations": []})
                st["total"] += 1
                if rep.get("verdict") == "INCOMPLETE":
                    st["incomplete"] += 1
                    if ag == "News":
                        bucket["news_incomplete"] += 1
                else:
                    st["complete"] += 1
                    complete_roles += 1
                dur = rep.get("duration_ms")
                if isinstance(dur, (int, float)) and dur >= 0:
                    st["durations"].append(dur)
                    durations.append(dur)
            if complete_roles >= 5:
                all_five_complete += 1
                bucket["all_five_complete"] += 1
            if durations:
                e2e_parallel_ms.append(max(durations))
                e2e_total_ms.append(sum(durations))
        specialists = {}
        for ag, st in sorted(role_stats.items()):
            durs = st["durations"]
            specialists[ag] = {
                "total": st["total"],
                "complete": st["complete"],
                "incomplete": st["incomplete"],
                "completion_rate_pct": round(st["complete"] / max(1, st["total"]) * 100, 1),
                "latency_avg_ms": round(sum(durs) / len(durs)) if durs else None,
                "latency_p50_ms": _percentile(durs, 0.5),
                "latency_p95_ms": _percentile(durs, 0.95),
            }
        from backend.lifecycle import day_key
        today_key = day_key()
        wasted_by_provider = {}
        complete_reviews_rem = 0
        try:
            rtr_cfg = settings_for(store)
            rl_map = {**load_rate_limits(store), **getattr(providers, "rate_limits", {})}
            now_rl = __import__("time").time()
            complex_rem = 0
            total_rem = 0
            with store.connect() as conn:
                for pr_row in conn.execute("""
                    SELECT provider, COUNT(*) as total,
                           SUM(CASE WHEN status='VALID' THEN 1 ELSE 0 END) as valid,
                           SUM(CASE WHEN status!='VALID' THEN 1 ELSE 0 END) as wasted
                    FROM ai_router_attempts WHERE day=? GROUP BY provider
                """, (today_key,)):
                    wasted_by_provider[pr_row[0]] = {"total": pr_row[1], "valid": pr_row[2], "wasted": pr_row[3]}
                for prof in rtr_cfg.profiles:
                    if not prof.enabled or prof.provider in rtr_cfg.providers_disabled or prof.tier != "free":
                        continue
                    used_m = conn.execute(
                        "SELECT COUNT(*) FROM ai_router_attempts WHERE day=? AND provider=? AND model=?",
                        (today_key, prof.provider, prof.model),
                    ).fetchone()[0]
                    rem_m = max(0, prof.daily_requests - used_m)
                    rl_s = rl_map.get((prof.provider, prof.model))
                    if rl_s and rl_s.get("remaining_requests") is not None and (rl_s.get("reset_requests_at") or 0) > now_rl:
                        rem_m = min(rem_m, max(0, rl_s["remaining_requests"]))
                    total_rem += rem_m
                    if prof.complex:
                        complex_rem += rem_m
            complete_reviews_rem = min(complex_rem // 2, total_rem // 5)
        except Exception as exc:  # noqa: BLE001
            log.warning("router quota lookup failed in research_metrics: %s", exc)
        rc_hits = readiness_cache["hits"]
        rc_misses = readiness_cache["misses"]
        from backend.split_key_router import SplitKeyRoleRouter
        split_status = SplitKeyRoleRouter().status(store, providers=providers)
        spend_usd_val = _ai_spend_usd(store)
        from backend.ai_providers import is_free_only_enforced
        free_only = is_free_only_enforced(store)
        unified_spend = {
            "usd": round(float(spend_usd_val or 0.0), 4),
            "paid_daily_inr": round(float(split_status.get("paid_daily_inr") or 0.0), 4),
            "paid_monthly_inr": round(float(split_status.get("paid_monthly_inr") or 0.0), 4),
            "historical_paid_daily_inr": round(float(split_status.get("paid_daily_inr") or 0.0), 4),
            "historical_paid_monthly_inr": round(float(split_status.get("paid_monthly_inr") or 0.0), 4),
            "paid_monthly_cap_inr": round(float(split_status.get("paid_monthly_cap_inr") or 0.0), 2),
            "free_only_enforced": free_only,
            "paid_active": False if free_only else bool(split_status.get("paid_monthly_inr") or split_status.get("main_brain_tier") == "paid_tier_1"),
            "paid_provider": None if free_only else ("gemini_paid" if (split_status.get("paid_monthly_inr") or split_status.get("main_brain_tier") == "paid_tier_1") else None),
        }
        payload = {
            "total_decisions": total_decisions,
            "legacy_excluded_count": legacy_excluded_count,
            "all_five_complete": all_five_complete,
            "all_five_completion_rate_pct": round(all_five_complete / max(1, total_decisions) * 100, 1),
            "complete_reviews_remaining_today": complete_reviews_rem,
            "wasted_calls_today": wasted_by_provider,
            "ai_spend_usd": spend_usd_val,
            "unified_spend": unified_spend,
            "news_approvability": _news_approvability(store, policy),
            "split_key_routing": split_status,
            "v222_split_utc": v222_split,
            "metrics_epoch": v222_split,
            "decisions_by_era": split_stats,
            "actions": actions,
            "decision_latency_ms": {
                "parallel_wall_avg_ms": round(sum(e2e_parallel_ms) / len(e2e_parallel_ms)) if e2e_parallel_ms else None,
                "parallel_wall_p50_ms": _percentile(e2e_parallel_ms, 0.5),
                "parallel_wall_p95_ms": _percentile(e2e_parallel_ms, 0.95),
                "sum_specialist_avg_ms": round(sum(e2e_total_ms) / len(e2e_total_ms)) if e2e_total_ms else None,
            },
            "specialists": specialists,
            "news_sources": news_sources_rows,
            "news_matching": news_matching,
            "readiness_cache": {
                "hits": rc_hits,
                "misses": rc_misses,
                "hit_rate_pct": round(rc_hits / max(1, rc_hits + rc_misses) * 100, 1),
                "ttl_seconds": READINESS_CACHE_TTL_SECONDS,
            },
        }
        with cache_lock:
            metrics_cache[cache_key] = (monotonic() + ROUTE_CACHE_TTL_SECONDS, payload)
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @router.put("/ai-router")
    def save_router(config: RouterSettings, request: Request):
        localhost_settings(request)
        store = current_store()
        from backend.ai_providers import is_free_only_enforced
        if is_free_only_enforced(store):
            config = config.model_copy(update={"mode": "free", "paid_authorized": False})
        with store.connect() as conn:
            conn.execute("INSERT OR REPLACE INTO settings VALUES('ai_router',?)", (config.model_dump_json(),))
            store.audit("ai_routing_settings_applied", {"mode": config.mode, "paid": config.paid_authorized,
                                                       "free_only_enforced": is_free_only_enforced(store),
                                                       "models": len(config.profiles)}, conn)
        invalidate_caches()
        return config

    @router.post("/ai-router/reset")
    def reset_circuits(request: Request):
        localhost_settings(request)
        store = current_store()
        with store.connect() as conn:
            conn.execute("DELETE FROM ai_router_circuits")
            store.audit("ai_router_circuits_reset", {}, conn)
        invalidate_caches()
        return {"reset": True}

    @router.post("/ai-router/test")
    async def test_router(probe: RouterProbe, request: Request):
        localhost_settings(request)
        store = current_store()

        def validate(raw):
            value = json.loads(raw)
            if value != {"verdict": "CHECKED", "references": ["test"]}:
                raise ValueError("Invalid diagnostic response")
            return value

        exclude = None
        if probe.skip_primary:
            choices = ai_router.ranked(store, probe.agent, 1024, diagnostic=True)
            if len(choices) < 2:
                raise HTTPException(409, "Configure two eligible free or local models to test the backup route")
            first = choices[0].profile
            exclude = f"{first.provider}/{first.model}"
        try:
            _, route = await ai_router.complete(store, probe.agent,
                'Return only this JSON object exactly: {"verdict":"CHECKED","references":["test"]}.',
                {"symbol": "ROUTER_TEST"}, validate, diagnostic=True, only=probe.model, exclude=exclude,
                max_tokens=128, output_schema=DiagnosticReply.model_json_schema())
        except ProviderError as error:
            raise HTTPException(409, str(error)) from None
        return {"route": route, "excluded_primary": exclude}

    @router.get("/ai-router/ollama")
    async def ollama_status(request: Request):
        localhost_settings(request)
        store = current_store()
        config = config_for(store, "ollama")
        resources = await run_in_threadpool(local_resources, store.path)
        status = {"host": resources, "installed": [], "loaded": [], "running": False}
        try:
            async with asyncio.timeout(4):
                installed = await providers.installed_models(config, refresh=True)
                status.update(running=True, installed=installed)
                running = await providers.request("ollama", config, "/api/ps", native=True)
                status["loaded"] = [{key: item.get(key) for key in ("name", "size", "size_vram", "context_length")}
                                    for item in running.get("models", [])[:20] if isinstance(item, dict)]
        except (TimeoutError, ProviderError) as error:
            status["error"] = str(error) or "Local Ollama did not respond within four seconds"
        capacity = resources["ram_available"] or 0
        status["fits_available_memory"] = [item["name"] for item in status["installed"] if item["size"] * 1.5 <= capacity]
        return status

    return router
