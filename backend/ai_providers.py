"""Explicit model transport, encrypted keys, and persisted inference usage."""

import asyncio
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from decimal import Decimal, ROUND_UP
import json
import math
import re
from collections import defaultdict
from threading import Lock
from time import perf_counter
from urllib.parse import urlsplit

import httpx2
from pydantic import BaseModel, ConfigDict, Field
from backend.lifecycle import active as active_session_row, day_key, entry_cutoff, held_ai_calls, settings_of
from time import time
from uuid import uuid4

from backend.upstox_secret import WindowsTokenStore

FREE_ONLY_POLICY_DEFAULT = True
MAX_CANDIDATE_FAILOVER_REFUNDS = 3


def is_free_only_enforced(store=None) -> bool:
    """Global hard-stop enforcing zero paid API routing regardless of UI/DB settings."""
    return FREE_ONLY_POLICY_DEFAULT


def is_main_brain_paid_enabled(store=None) -> bool:
    """Return True ONLY when explicitly enabled in store settings for Main Brain synthesis.
    Specialists, AI router profiles, Learning Loop, and Buddy remain strictly FREE_ONLY."""
    if store is None:
        return False
    try:
        with store.connect() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key='main_brain_paid_enabled'").fetchone()
        return bool(row and str(row[0] or "").strip().lower() == "true")
    except Exception:
        return False


ENDPOINTS = {
    "openai": "https://api.openai.com/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
    "anthropic": "https://api.anthropic.com/v1",
    "groq": "https://api.groq.com/openai/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "ollama": "http://127.0.0.1:11434/v1",
    "compatible": "",
}


class ProviderConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    model: str = Field("", max_length=160)
    endpoint: str = Field("", max_length=250)
    timeout: int = Field(20, ge=3, le=90)
    daily_tokens: int = Field(20000, ge=1000, le=10_000_000)
    monthly_tokens: int = Field(200000, ge=1000, le=100_000_000)
    daily_requests: int = Field(200, ge=1, le=50000)
    input_usd_per_million: float = Field(0, ge=0, le=10000, allow_inf_nan=False)
    output_usd_per_million: float = Field(0, ge=0, le=10000, allow_inf_nan=False)
    free_tier_confirmed: bool = False
    concurrency: int = Field(1, ge=1, le=2)


class ProviderError(Exception):
    def __init__(self, message, status=None, retry_after=None, *, scope=None, kind=None, code=None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after
        self.scope = scope
        self.kind = kind
        self.code = code


def _sanitize_error_text(value, limit=160):
    if not value:
        return ""
    text = str(value).replace("\n", " ").replace("\r", " ").strip()
    import re
    text = re.sub(r"(?i)(bearer\s+|sk-|gsk_|AIza)[A-Za-z0-9_\-\.]{6,}", "[REDACTED]", text)
    return text[:limit]


def _extract_error_detail(response):
    """Return (code, sanitized_message) from an OpenAI-compatible error JSON body."""
    try:
        payload = response.json()
    except (ValueError, TypeError):
        return None, ""
    if not isinstance(payload, dict):
        return None, ""
    err = payload.get("error")
    if isinstance(err, dict):
        code = err.get("code") or err.get("type")
        msg = _sanitize_error_text(err.get("message"))
        return (str(code)[:64] if code else None), msg
    if isinstance(err, str):
        return None, _sanitize_error_text(err)
    return None, ""


def _classify_provider_error(status, code=None, message=""):
    code_l = (code or "").lower()
    msg_l = (message or "").lower()
    if status in (401, 403):
        return "auth"
    if status == 402:
        return "billing"
    if status == 404:
        return "not_found"
    if status == 429:
        return "rate_limit"
    if status == 422:
        return "invalid_schema"
    if status == 400:
        if "json_validate_failed" in code_l or "failed to validate json" in msg_l or "json_validate" in msg_l:
            return "invalid_schema"
        return "invalid_request"
    if status is not None and status >= 500:
        return "transient"
    return "unknown"


def retry_seconds(value):
    try:
        return max(1, int(value))
    except (ValueError, TypeError):
        try:
            return max(1, int(parsedate_to_datetime(value).timestamp() - time()))
        except (ValueError, TypeError, OverflowError):
            return None


def endpoint_for(name, config):
    value = (config.endpoint.strip() or ENDPOINTS[name]).rstrip("/")
    if name == "gemini" and value in {"https://generativelanguage.googleapis.com", "https://generativelanguage.googleapis.com/v1beta",
                                       ENDPOINTS[name] + "/chat/completions", ENDPOINTS[name] + "/models"}:
        value = ENDPOINTS[name]
    parts = urlsplit(value)
    if name in {"ollama", "compatible"}:
        allowed = (parts.scheme == "http" and parts.hostname in {"127.0.0.1", "localhost", "::1"}
                   or name == "compatible" and parts.scheme == "https" and parts.hostname)
        if not allowed or parts.username or parts.password or parts.query or parts.fragment:
            raise ProviderError("Configure an HTTPS endpoint or local loopback inference server")
        if name == "ollama":
            if parts.path not in ("", "/v1"):
                raise ProviderError("Ollama must use its loopback base URL or /v1 URL")
            value = value.removesuffix("/v1") + "/v1"
    elif value != ENDPOINTS[name]:
        raise ProviderError("Use the official endpoint for this provider")
    return value


def local_inference(name, config):
    if name not in {"ollama", "compatible"}:
        return False
    try:
        endpoint = urlsplit(endpoint_for(name, config))
    except (ProviderError, ValueError):
        return False
    return endpoint.scheme == "http" and endpoint.hostname in {"127.0.0.1", "localhost", "::1"}


def config_for(store, name):
    with store.connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key=?", ("ai_provider:" + name,)).fetchone()
    return ProviderConfig.model_validate_json(row[0]) if row else ProviderConfig()


def _parse_reset_duration(raw):
    """Parse Groq-style duration strings like '24h0m0s', '19h55m12s', '787ms', '1.5s' into seconds."""
    if not raw:
        return None
    import re
    text = str(raw).strip().lower()
    if not text:
        return None
    total = 0.0
    matched = False
    for val, unit in re.findall(r"(\d+(?:\.\d+)?)(ms|h|m|s)", text):
        matched = True
        v = float(val)
        total += v / 1000.0 if unit == "ms" else v * 3600.0 if unit == "h" else v * 60.0 if unit == "m" else v
    return max(0.0, total) if matched else None


def _extract_ratelimit_headers(headers):
    """Return normalized rate-limit snapshot from x-ratelimit-* headers, or None."""
    if not headers:
        return None
    low = {str(k).lower(): v for k, v in headers.items()}
    rem_req = low.get("x-ratelimit-remaining-requests")
    rem_tok = low.get("x-ratelimit-remaining-tokens")
    lim_req = low.get("x-ratelimit-limit-requests")
    lim_tok = low.get("x-ratelimit-limit-tokens")
    if rem_req is None and rem_tok is None:
        return None
    now = time()
    rst_req = _parse_reset_duration(low.get("x-ratelimit-reset-requests"))
    rst_tok = _parse_reset_duration(low.get("x-ratelimit-reset-tokens"))
    try:
        rem_req_int = int(rem_req) if rem_req is not None else None
        reset_req_at = (now + rst_req) if rst_req is not None else ((now + 60.0) if rem_req_int == 0 else None)
        return {
            "limit_requests": int(lim_req) if lim_req is not None else None,
            "remaining_requests": rem_req_int,
            "reset_requests_at": reset_req_at,
            "limit_tokens": int(lim_tok) if lim_tok is not None else None,
            "remaining_tokens": int(rem_tok) if rem_tok is not None else None,
            "reset_tokens_at": (now + rst_tok) if rst_tok is not None else None,
            "observed_at": now,
        }
    except (ValueError, TypeError):
        return None


RATE_LIMIT_SCHEMA = """
CREATE TABLE IF NOT EXISTS ai_provider_rate_limits (
  provider TEXT NOT NULL,
  model TEXT NOT NULL,
  limit_requests INTEGER,
  remaining_requests INTEGER,
  reset_requests_at REAL,
  limit_tokens INTEGER,
  remaining_tokens INTEGER,
  reset_tokens_at REAL,
  observed_at REAL NOT NULL,
  PRIMARY KEY(provider, model)
);
"""


def persist_rate_limit(store, provider, model, snap):
    if store is None or not snap or not model:
        return
    with store.connect() as conn:
        conn.execute(RATE_LIMIT_SCHEMA)
        conn.execute("""INSERT OR REPLACE INTO ai_provider_rate_limits
            (provider, model, limit_requests, remaining_requests, reset_requests_at,
             limit_tokens, remaining_tokens, reset_tokens_at, observed_at)
            VALUES (?,?,?,?,?,?,?,?,?)""", (
            provider, model,
            snap.get("limit_requests"), snap.get("remaining_requests"), snap.get("reset_requests_at"),
            snap.get("limit_tokens"), snap.get("remaining_tokens"), snap.get("reset_tokens_at"),
            snap.get("observed_at", time()),
        ))


def load_rate_limits(store, now=None):
    if store is None:
        return {}
    now = time() if now is None else now
    out = {}
    with store.connect() as conn:
        conn.execute(RATE_LIMIT_SCHEMA)
        for r in conn.execute("SELECT * FROM ai_provider_rate_limits"):
            snap = dict(r)
            # Ignore expired remaining=0 request snapshots
            if snap.get("remaining_requests") == 0 and (snap.get("reset_requests_at") or 0) <= now:
                snap["remaining_requests"] = None
            out[(snap["provider"], snap["model"])] = snap
    return out


MAX_EXTRA_KEYS = 10


def _strip_json_fence(text: str) -> str:
    """Remove outer ```json / ``` markdown code fences when a model wraps its JSON object."""
    s = text.strip()
    if s.startswith("```") and s.endswith("```"):
        first_nl = s.find("\n")
        if first_nl != -1:
            inner = s[first_nl + 1 : -3].strip()
            if inner:
                return inner
    return text


VALID_KEY_TIERS = ("free", "paid")
VALID_ROLE_SCOPES = ("any", "main_agent")
MAIN_AGENT_ROLES = frozenset({"main brain", "main_brain", "main_agent", "buddy"})
DEFAULT_PAID_MONTHLY_CAP_INR = 950.0


def _normalize_key_tier(raw, default="free") -> str:
    val = str(raw if raw is not None else default).strip().lower()
    if val not in VALID_KEY_TIERS:
        raise ProviderError("Key billing tier must be 'free' or 'paid'", 422)
    return val


def _normalize_role_scope(raw, tier: str) -> str:
    default = "main_agent" if tier == "paid" else "any"
    val = str(raw if raw is not None else default).strip().lower()
    if val not in VALID_ROLE_SCOPES:
        raise ProviderError("Key role scope must be 'any' or 'main_agent'", 422)
    return val


def _normalize_monthly_cap_inr(raw, tier: str) -> float:
    if raw is None or raw == "":
        return DEFAULT_PAID_MONTHLY_CAP_INR if tier == "paid" else 0.0
    try:
        val = float(raw)
    except (TypeError, ValueError):
        raise ProviderError("Monthly INR cap must be a valid number", 422) from None
    if not math.isfinite(val) or val < 0.0 or val > 100000.0:
        raise ProviderError("Monthly INR cap must be between 0 and 100000", 422)
    if tier == "paid" and val <= 0.0:
        raise ProviderError("Paid key requires a positive monthly INR cap", 422)
    return round(val, 2)


_KEY_MODEL_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9:._/\-@]{0,159}$")
_KEY_MODEL_SECRET_RE = re.compile(r"(AIza[0-9A-Za-z_\-]{10,}|gsk_[0-9A-Za-z_\-]{10,}|sk-[0-9A-Za-z_\-]{10,}|Bearer\s+)", re.IGNORECASE)


def _normalize_key_model(raw, provider: str = "") -> str:
    val = str(raw if raw is not None else "").strip()
    if not val:
        return ""
    if provider == "gemini":
        val = val.removeprefix("models/")
    if _KEY_MODEL_SECRET_RE.search(val) or not _KEY_MODEL_RE.match(val):
        raise ProviderError("Model must be a valid model ID (not a secret or API key)", 422)
    return val


def extra_key_metadata(store, name: str) -> list[dict]:
    """Return non-secret metadata [{slot, label, endpoint, model, tier, role_scope, monthly_cap_inr}] for extra DPAPI keys."""
    if store is None:
        return []
    with store.connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key=?", ("ai_provider_keys:" + name,)).fetchone()
    if not row:
        return []
    try:
        items = json.loads(row[0])
    except (ValueError, TypeError):
        return []
    if not isinstance(items, list):
        return []
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        slot = item.get("slot")
        if isinstance(slot, int) and 1 <= slot <= MAX_EXTRA_KEYS:
            raw_tier = str(item.get("tier") or "free").strip().lower()
            tier = raw_tier if raw_tier in VALID_KEY_TIERS else "free"
            raw_scope = str(item.get("role_scope") or ("main_agent" if tier == "paid" else "any")).strip().lower()
            role_scope = raw_scope if raw_scope in VALID_ROLE_SCOPES else ("main_agent" if tier == "paid" else "any")
            try:
                raw_cap = float(item.get("monthly_cap_inr", DEFAULT_PAID_MONTHLY_CAP_INR if tier == "paid" else 0.0))
                cap = round(min(100000.0, max(0.0, raw_cap)), 2) if math.isfinite(raw_cap) else (DEFAULT_PAID_MONTHLY_CAP_INR if tier == "paid" else 0.0)
            except (TypeError, ValueError):
                cap = DEFAULT_PAID_MONTHLY_CAP_INR if tier == "paid" else 0.0
            try:
                raw_model = _normalize_key_model(item.get("model"), name)
            except ProviderError:
                raw_model = ""
            out.append({
                "slot": slot,
                "label": str(item.get("label") or f"Key {slot + 1}")[:48],
                "endpoint": str(item.get("endpoint") or "")[:250],
                "model": raw_model,
                "tier": tier,
                "role_scope": role_scope,
                "monthly_cap_inr": cap,
            })
    return sorted(out, key=lambda x: x["slot"])


def save_extra_key_metadata(store, name: str, items: list[dict]) -> None:
    clean = []
    for i in sorted(items, key=lambda x: int(x["slot"])):
        tier = _normalize_key_tier(i.get("tier"), "free")
        role_scope = _normalize_role_scope(i.get("role_scope"), tier)
        cap = _normalize_monthly_cap_inr(i.get("monthly_cap_inr"), tier)
        clean_model = _normalize_key_model(i.get("model"), name)
        clean.append({
            "slot": int(i["slot"]),
            "label": str(i.get("label") or f"Key {i['slot'] + 1}")[:48],
            "endpoint": str(i.get("endpoint") or "")[:250],
            "model": clean_model,
            "tier": tier,
            "role_scope": role_scope,
            "monthly_cap_inr": cap,
        })
    store.set_setting("ai_provider_keys:" + name, json.dumps(clean))


class Providers:
    def __init__(self, transport=None):
        self.transport = transport
        self.semaphore = asyncio.Semaphore(5)
        self.budget_lock = Lock()
        self._paid_lock = asyncio.Lock()
        self.health = {}
        self.rate_limits = {}
        self.local_slots = {1: asyncio.Semaphore(1), 2: asyncio.Semaphore(2)}
        self.local_inventory = {}
        self._key_cursor = defaultdict(int)
        self._key_blocked_until = {}

    def secret(self, name):
        base = WindowsTokenStore().path.parent
        return WindowsTokenStore(base / ("ai-" + name + ".dpapi"))

    def extra_secret(self, name: str, slot: int):
        if not (1 <= int(slot) <= MAX_EXTRA_KEYS):
            raise ValueError("Invalid key slot")
        base = WindowsTokenStore().path.parent
        return WindowsTokenStore(base / f"ai-{name}-k{int(slot)}.dpapi")

    def key_entries(self, store, name: str, *, tier: str | None = None, role: str | None = None, model: str | None = None) -> list[dict]:
        """Return saved key entries (primary + extra slots) filtered by tier/role/model. Tokens stay strictly in memory."""
        entries = []
        primary_store = self.secret(name)
        if primary_store.path.is_file() and callable(getattr(primary_store, "load", None)):
            try:
                tok = primary_store.load()
                if tok:
                    entries.append({
                        "id": "primary", "label": "Primary", "slot": None, "endpoint": "", "model": "",
                        "tier": "free", "role_scope": "any", "monthly_cap_inr": 0.0, "token": tok,
                    })
            except (OSError, ValueError):
                pass
        for meta in extra_key_metadata(store, name):
            slot = meta["slot"]
            es = self.extra_secret(name, slot)
            if not es.path.is_file() or not callable(getattr(es, "load", None)):
                continue
            try:
                tok = es.load()
                if tok:
                    entries.append({
                        "id": f"k{slot}", "label": meta["label"], "slot": slot, "endpoint": meta["endpoint"],
                        "model": meta.get("model", ""),
                        "tier": meta["tier"], "role_scope": meta["role_scope"], "monthly_cap_inr": meta["monthly_cap_inr"],
                        "token": tok,
                    })
            except (OSError, ValueError):
                pass
        if tier is not None:
            want_tier = _normalize_key_tier(tier)
            entries = [e for e in entries if e["tier"] == want_tier]
        if role is not None and role.strip().lower() not in MAIN_AGENT_ROLES:
            entries = [e for e in entries if e["role_scope"] != "main_agent"]
        if model:
            want_model = _normalize_key_model(model, name)
            if want_model:
                entries = [e for e in entries if e.get("model", "") in ("", want_model)]
                entries.sort(key=lambda e: 0 if e.get("model", "") == want_model else 1)
        return entries

    def key_count(self, store, name: str, *, tier: str | None = None) -> int:
        want_tier = _normalize_key_tier(tier) if tier is not None else None
        count = 1 if (self.secret(name).path.is_file() and (want_tier is None or want_tier == "free")) else 0
        for meta in extra_key_metadata(store, name):
            if want_tier is not None and meta["tier"] != want_tier:
                continue
            if self.extra_secret(name, meta["slot"]).path.is_file():
                count += 1
        return count

    def add_extra_key(
        self,
        store,
        name: str,
        token: str,
        *,
        label: str = "",
        endpoint: str = "",
        model: str = "",
        tier: str = "free",
        role_scope: str | None = None,
        monthly_cap_inr: float | None = None,
    ) -> dict:
        token = (token or "").strip()
        if not (20 <= len(token) <= 4096) or not token.isascii() or any(ord(c) <= 32 for c in token):
            raise ProviderError("The API key must be 20-4096 printable ASCII characters with no spaces", 422)
        clean_tier = _normalize_key_tier(tier, "free")
        clean_scope = _normalize_role_scope(role_scope, clean_tier)
        clean_cap = _normalize_monthly_cap_inr(monthly_cap_inr, clean_tier)
        clean_model = _normalize_key_model(model, name)
        ep = (endpoint or "").strip()
        if ep:
            if name != "compatible":
                raise ProviderError("Custom endpoints are only supported for OpenAI-compatible providers", 422)
            ep = endpoint_for("compatible", ProviderConfig(endpoint=ep))
        meta = extra_key_metadata(store, name)
        used = {m["slot"] for m in meta}
        free_slots = [s for s in range(1, MAX_EXTRA_KEYS + 1) if s not in used]
        if not free_slots:
            raise ProviderError(f"Maximum of {MAX_EXTRA_KEYS} additional keys reached for {name}", 422)
        slot = free_slots[0]
        clean_label = (label or "").strip()[:48] or f"Key {slot + 1}"
        if token in clean_label or (ep and token in ep) or (clean_model and token in clean_model):
            raise ProviderError("Enter the credential only in the API key field", 422)
        self.extra_secret(name, slot).save(token)
        meta.append({
            "slot": slot, "label": clean_label, "endpoint": ep, "model": clean_model,
            "tier": clean_tier, "role_scope": clean_scope, "monthly_cap_inr": clean_cap,
        })
        save_extra_key_metadata(store, name, meta)
        for k in list(self._key_blocked_until):
            if k[0] == name:
                self._key_blocked_until.pop(k, None)
        self.health.pop(name, None)
        return {
            "slot": slot, "label": clean_label, "endpoint": ep, "model": clean_model,
            "tier": clean_tier, "role_scope": clean_scope, "monthly_cap_inr": clean_cap,
            "key_count": self.key_count(store, name),
            "free_key_count": self.key_count(store, name, tier="free"),
            "paid_key_count": self.key_count(store, name, tier="paid"),
        }

    def update_extra_key(
        self,
        store,
        name: str,
        slot: int,
        *,
        label: str | None = None,
        model: str | None = None,
        tier: str | None = None,
        role_scope: str | None = None,
        monthly_cap_inr: float | None = None,
    ) -> dict:
        slot = int(slot)
        if not (1 <= slot <= MAX_EXTRA_KEYS):
            raise ProviderError("Invalid key slot", 422)
        meta = extra_key_metadata(store, name)
        target = next((m for m in meta if m["slot"] == slot), None)
        if target is None:
            raise ProviderError("Additional key slot not found", 404)
        new_tier = _normalize_key_tier(tier, target["tier"]) if tier is not None else target["tier"]
        if role_scope is not None:
            new_scope = _normalize_role_scope(role_scope, new_tier)
        elif tier is not None:
            new_scope = "main_agent" if new_tier == "paid" else "any"
        else:
            new_scope = target["role_scope"]
        if monthly_cap_inr is not None:
            new_cap = _normalize_monthly_cap_inr(monthly_cap_inr, new_tier)
        elif tier is not None and new_tier == "paid" and target["monthly_cap_inr"] <= 0:
            new_cap = DEFAULT_PAID_MONTHLY_CAP_INR
        elif tier is not None and new_tier == "free":
            new_cap = 0.0
        else:
            new_cap = target["monthly_cap_inr"]
        new_label = (label or "").strip()[:48] or target["label"] if label is not None else target["label"]
        new_model = _normalize_key_model(model, name) if model is not None else target.get("model", "")
        target.update({"label": new_label, "model": new_model, "tier": new_tier, "role_scope": new_scope, "monthly_cap_inr": new_cap})
        save_extra_key_metadata(store, name, meta)
        self._key_blocked_until.pop((name, f"k{slot}"), None)
        return {
            **target,
            "key_count": self.key_count(store, name),
            "free_key_count": self.key_count(store, name, tier="free"),
            "paid_key_count": self.key_count(store, name, tier="paid"),
        }

    def remove_extra_key(self, store, name: str, slot: int) -> dict:
        slot = int(slot)
        if not (1 <= slot <= MAX_EXTRA_KEYS):
            raise ProviderError("Invalid key slot", 422)
        meta = extra_key_metadata(store, name)
        if not any(m["slot"] == slot for m in meta):
            raise ProviderError("Additional key slot not found", 404)
        self.extra_secret(name, slot).path.unlink(missing_ok=True)
        meta = [m for m in meta if m["slot"] != slot]
        save_extra_key_metadata(store, name, meta)
        self._key_blocked_until.pop((name, f"k{slot}"), None)
        return {"removed": True, "key_count": self.key_count(store, name)}

    def _headers_for_token(self, name: str, token: str) -> dict:
        if name == "ollama":
            return {}
        if name == "anthropic":
            return {"x-api-key": token, "anthropic-version": "2023-06-01"}
        return {"Authorization": "Bearer " + token} if token else {}

    def headers(self, name):
        if name == "ollama":
            return {}
        try:
            token = self.secret(name).load()
        except (OSError, ValueError):
            raise ProviderError("Windows could not unlock the AI credential") from None
        if not token and name not in {"ollama", "compatible"}:
            raise ProviderError("Save the credential for this provider first", 401)
        if name == "anthropic":
            return {"x-api-key": token, "anthropic-version": "2023-06-01"}
        return {"Authorization": "Bearer " + token} if token else {}

    async def _send_once(self, name, base, config, suffix, body, headers, on_dispatch, before):
        slots = self.local_slots[config.concurrency] if name == "ollama" else self.semaphore
        async with asyncio.timeout(config.timeout + 1), slots:
            async with httpx2.AsyncClient(timeout=config.timeout, trust_env=False, follow_redirects=False,
                                          transport=self.transport) as client:
                if on_dispatch:
                    on_dispatch()
                response = await client.request("POST" if body is not None else "GET", base + suffix,
                                                headers=headers, json=body)
        rl_snap = _extract_ratelimit_headers(response.headers)
        if rl_snap is not None:
            model_key = body.get("model") if isinstance(body, dict) else None
            self.rate_limits[(name, model_key or "")] = rl_snap
        if not response.is_success:
            status = response.status_code
            message = {401: "Provider rejected its saved credential", 403: "Provider denied access to the requested API",
                       404: "Provider could not find this model or endpoint", 429: "Provider rate limit reached"}
            scope = None
            err_code, err_detail = _extract_error_detail(response)
            retry = retry_seconds(response.headers.get("Retry-After"))
            if name == "gemini" and status in (400, 429):
                try:
                    details = response.json().get("error", {}).get("details", [])
                    if any(isinstance(item, dict) and item.get("reason") in {"API_KEY_INVALID", "API_KEY_EXPIRED", "API_KEY_SERVICE_BLOCKED"}
                           for item in details):
                        status = 401
                    quotas = [item for item in details if isinstance(item, dict) and item.get("violations")]
                    if any(isinstance(item, dict) and not item.get("quotaDimensions", {}).get("model")
                           for group in quotas for item in group.get("violations", [])):
                        scope = "provider"
                    for item in details:
                        candidate = str(item.get("retryDelay", "")).removesuffix("s") if isinstance(item, dict) else ""
                        if candidate and retry is None:
                            retry = max(1, int(float(candidate)))
                except (ValueError, TypeError, AttributeError, OverflowError):
                    pass
            kind = _classify_provider_error(status, err_code, err_detail)
            text = message.get(status, f"Provider returned HTTP {status}")
            if status == 400 and (err_code or err_detail):
                suffix_parts = [p for p in (err_code, err_detail) if p]
                text = f"{text}: {' - '.join(suffix_parts)}"
            raise ProviderError(text, status, retry, scope=scope, kind=kind, code=err_code)
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError
        if isinstance(data.get("error"), dict) and not data.get("choices") and not data.get("content") and not data.get("message"):
            err = data["error"]
            raw_code = err.get("code")
            err_status = raw_code if isinstance(raw_code, int) and 400 <= raw_code < 600 else 502
            err_msg = _sanitize_error_text(err.get("message")) or "Provider returned an error envelope"
            err_kind = _classify_provider_error(err_status, str(raw_code) if raw_code else None, err_msg)
            raise ProviderError(err_msg, err_status, scope="model" if err_status != 429 else None, kind=err_kind,
                                code=str(raw_code)[:64] if raw_code else None)
        self.health[name] = {"status": "OK", "last_success": datetime.now(UTC).isoformat(),
                             "latency_ms": round((perf_counter() - before) * 1000), "last_error": None}
        return data

    async def request(self, name, config, suffix, body=None, *, native=False, on_dispatch=None, store=None, key_tier="free", role=None):
        base = endpoint_for(name, config)
        if native and name == "ollama":
            base = base.removesuffix("/v1")
        before = perf_counter()
        want_tier = _normalize_key_tier(key_tier, "free")
        if want_tier == "paid" and is_free_only_enforced(store):
            allow_main_brain = (
                name == "gemini"
                and str(role or "").strip().lower() in ("main_agent", "main brain")
                and is_main_brain_paid_enabled(store)
            )
            if not allow_main_brain:
                raise PermissionError("FREE_ONLY enforced: paid provider requests are blocked")
        use_pool = store is not None and name != "ollama" and (want_tier == "paid" or bool(extra_key_metadata(store, name)))
        if use_pool:
            req_model = body.get("model") if isinstance(body, dict) else None
            entries = self.key_entries(store, name, tier=want_tier, role=role, model=req_model)
            if not entries:
                if want_tier == "free":
                    raise ProviderError("No free-tier API key is saved for this provider", 401)
                raise ProviderError("No paid API key is configured for this role", 401)
            now_t = time()
            healthy = [e for e in entries if self._key_blocked_until.get((name, e["id"]), 0) <= now_t]
            candidates = healthy if healthy else [min(entries, key=lambda e: self._key_blocked_until.get((name, e["id"]), 0))]
            cursor_key = (name, want_tier)
            start = self._key_cursor[cursor_key] % len(candidates)
            self._key_cursor[cursor_key] = (start + 1) % max(1, len(candidates))
            rotated = candidates[start:] + candidates[:start]
            last_err = None
            for idx, entry in enumerate(rotated):
                entry_base = base
                if entry["endpoint"] and name == "compatible":
                    entry_base = endpoint_for("compatible", config.model_copy(update={"endpoint": entry["endpoint"]}))
                try:
                    return await self._send_once(
                        name, entry_base, config, suffix, body,
                        self._headers_for_token(name, entry["token"]),
                        on_dispatch if idx == 0 else None,
                        before,
                    )
                except (httpx2.HTTPError, TimeoutError, ValueError, ProviderError) as error:
                    safe = error if isinstance(error, ProviderError) else ProviderError(
                        "Provider unavailable or invalid response", scope="model", kind="transient")
                    last_err = safe
                    if safe.status in (429, 401, 402, 403):
                        cd = safe.retry_after if (safe.status == 429 and safe.retry_after) else (60 if safe.status == 429 else 3600)
                        self._key_blocked_until[(name, entry["id"])] = time() + min(86400, max(5, int(cd)))
                        if idx + 1 < len(rotated):
                            continue
                    elif safe.status in (500, 502, 503, 504) or safe.kind == "transient":
                        self._key_blocked_until[(name, entry["id"])] = time() + 15
                        if idx + 1 < len(rotated):
                            continue
                    break
            prior = self.health.get(name, {})
            self.health[name] = {**prior, "status": "ERROR", "last_error": str(last_err)}
            raise last_err from None
        try:
            return await self._send_once(name, base, config, suffix, body, self.headers(name), on_dispatch, before)
        except (httpx2.HTTPError, TimeoutError, ValueError, ProviderError) as error:
            safe = error if isinstance(error, ProviderError) else ProviderError(
                "Provider unavailable or invalid response", scope="model", kind="transient")
            prior = self.health.get(name, {})
            self.health[name] = {**prior, "status": "ERROR", "last_error": str(safe)}
            raise safe from None

    async def main_agent_paid_complete(
        self,
        store,
        prompt: str,
        payload: dict,
        *,
        max_tokens: int = 600,
        model: str = "gemini-3.5-flash",
        timeout: int = 8,
        expect_json: bool = False,
        agent: str = "Main Brain",
        decision_id: int | None = None,
    ) -> tuple[str, dict] | None:
        """Isolated paid Gemini call strictly for Main Agent roles with hard monthly INR cap tracking."""
        agent_norm = str(agent or "").strip().lower()
        if is_free_only_enforced(store) and not (
            is_main_brain_paid_enabled(store) and agent_norm in ("main brain", "main_agent")
        ):
            return None
        if store is None:
            return None
        entries = self.key_entries(store, "gemini", tier="paid", role="main_agent")
        if not entries:
            return None
        caps = [float(e["monthly_cap_inr"]) for e in entries if float(e.get("monthly_cap_inr") or 0) > 0]
        cap_inr = min(caps) if caps else DEFAULT_PAID_MONTHLY_CAP_INR
        from backend.split_key_router import PaidBudgetGuard, SplitKeyConfig
        guard = PaidBudgetGuard(SplitKeyConfig(
            paid_monthly_cap_inr=cap_inr,
            paid_daily_cap_inr=cap_inr,
            main_brain_model=model,
        ))
        cfg = ProviderConfig(enabled=True, model=model, timeout=max(3, min(90, int(timeout))))
        user_raw = json.dumps(payload, ensure_ascii=True, separators=(",", ":"))
        body: dict = {
            "model": model,
            "max_tokens": max(128, int(max_tokens)),
            "messages": [{"role": "system", "content": prompt}, {"role": "user", "content": user_raw}],
        }
        if model.startswith("gemini-3.") and "-lite" not in model:
            body["reasoning_effort"] = "low"
        if expect_json:
            body["response_format"] = {"type": "json_object"}
        before = perf_counter()
        async with self._paid_lock:
            spend = guard.spend_summary(store)
            if float(spend["monthly_inr"]) >= cap_inr:
                return None
            try:
                data = await self.request(
                    "gemini", cfg, "/chat/completions", body,
                    store=store, key_tier="paid", role="main_agent",
                )
            except (ProviderError, TimeoutError, ValueError, OSError):
                return None
            try:
                choice = data["choices"][0]
                message = choice["message"]
                raw_content = message.get("content")
                if isinstance(raw_content, list):
                    answer = "".join(
                        part.get("text", "") for part in raw_content
                        if isinstance(part, dict) and part.get("type") in (None, "text") and isinstance(part.get("text"), str)
                    )
                else:
                    answer = raw_content
                if not isinstance(answer, str) or not answer.strip():
                    return None
                usage = data.get("usage") or {}
                inbound = usage.get("prompt_tokens") or 0
                outbound = usage.get("completion_tokens") or 0
                comp_details = usage.get("completion_tokens_details") or {}
                thoughts = comp_details.get("reasoning_tokens") if isinstance(comp_details, dict) else 0
                cost_inr, usage_rowid = guard.record_usage_row(
                    store,
                    input_tokens=inbound,
                    output_tokens=outbound,
                    thoughts_tokens=thoughts or 0,
                    model=model,
                    decision_id=decision_id,
                    agent=agent,
                    in_tokens=inbound,
                    out_tokens=outbound,
                )
            except (KeyError, IndexError, TypeError, ValueError, AttributeError):
                return None
        elapsed_ms = round((perf_counter() - before) * 1000)
        return answer.strip(), {
            "provider": "gemini",
            "model": model,
            "tier": "paid",
            "agent": agent,
            "slot": entries[0]["slot"],
            "cost_inr": cost_inr,
            "usage_id": usage_rowid,
            "in_tokens": inbound,
            "out_tokens": outbound,
            "latency_ms": elapsed_ms,
            "monthly_cap_inr": cap_inr,
        }

    async def catalog(self, name, config, *, store=None):
        if name == "ollama":
            return [{"id": item["name"], "installed_bytes": item["size"]}
                    for item in await self.installed_models(config, refresh=True)]
        result = await self.request(name, config, "/models", store=store)
        entries = []
        for item in result.get("data", [])[:300]:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                continue
            profile = {"id": item["id"]}
            context = item.get("context_window") or item.get("context_length")
            if isinstance(context, int) and 0 < context <= 4_000_000:
                profile["context_tokens"] = context
            parameters = item.get("supported_parameters")
            if isinstance(parameters, list):
                profile["json_mode"] = "response_format" in parameters or "structured_outputs" in parameters
            if name == "openrouter" and isinstance(item.get("pricing"), dict):
                try:
                    rates = [float(item["pricing"][field]) * 1_000_000 for field in ("prompt", "completion")]
                    if all(0 <= rate <= 10000 for rate in rates):
                        profile.update(input_rate=rates[0], output_rate=rates[1])
                except (KeyError, ValueError, TypeError):
                    pass
            entries.append(profile)
        return entries

    async def models(self, name, config):
        return [item["id"] for item in await self.catalog(name, config)]

    async def installed_models(self, config, *, refresh=False):
        endpoint = endpoint_for("ollama", config)
        previous = self.local_inventory.get(endpoint)
        if previous and not refresh and time() - previous[0] < 60:
            return previous[1]
        result = await self.request("ollama", config, "/api/tags", native=True)
        local = []
        for value in result.get("models", [])[:300]:
            if not isinstance(value, dict) or not isinstance(value.get("name"), str) or not isinstance(value.get("size"), int):
                continue
            if value["size"] > 0 and not (value.get("remote_model") or value.get("remote_host") or value["name"].endswith((":cloud", "-cloud"))):
                local.append({"name": value["name"], "size": value["size"]})
        self.local_inventory[endpoint] = (time(), local)
        return local

    def usage(self, store, name):
        day = day_key()  # IST, same day key as the request rows (MR-05)
        month = day[:7]
        with store.connect() as conn:
            row = conn.execute(
                """SELECT COALESCE(SUM(CASE WHEN day=? THEN tokens ELSE 0 END),0), COALESCE(SUM(tokens),0),
                          COALESCE(SUM(cost),0) FROM ai_usage WHERE provider=? AND day LIKE ?""",
                (day, name, month + "%"),
            ).fetchone()
        return {"daily_tokens": row[0], "monthly_tokens": row[1], "estimated_monthly_usd": round(row[2], 6)}

    def reserve(self, store, name, config, charge):
        with self.budget_lock:
            usage = self.usage(store, name)
            if (usage["daily_tokens"] + charge > config.daily_tokens or
                    usage["monthly_tokens"] + charge > config.monthly_tokens):
                raise ProviderError("Provider token budget exceeded")
            with store.connect() as conn:
                return conn.execute("INSERT INTO ai_usage(provider,day,tokens,cost) VALUES (?,?,?,0)",
                                    (name, day_key(), charge)).lastrowid

    def settle_usage(self, store, usage_id, tokens, cost=0.0):
        if store is None or usage_id is None:
            return
        with self.budget_lock, store.connect() as conn:
            conn.execute("UPDATE ai_usage SET tokens=?,cost=? WHERE id=?",
                         (max(0, int(tokens)), float(cost), usage_id))

    def release_usage(self, store, usage_id):
        if store is None or usage_id is None:
            return
        with self.budget_lock, store.connect() as conn:
            conn.execute("UPDATE ai_usage SET tokens=0,cost=0 WHERE id=?", (usage_id,))

    def reserve_session(self, store, session_id, agent, symbol, name, config, inbound, outbound, *, research=False, work=None):
        identifier = str(uuid4())
        now = int(time())
        day = day_key(now)
        rate_in = Decimal(str(config.input_usd_per_million))
        rate_out = Decimal(str(config.output_usd_per_million))
        local_free = (local_inference(name, config) or config.free_tier_confirmed) and not (rate_in or rate_out)
        if not local_free and (not rate_in or not rate_out):
            raise ProviderError("Confirm a free tier or enter both paid-model rates")
        reserved = int((rate_in * inbound + rate_out * outbound).to_integral_value(rounding=ROUND_UP))
        table = "research_ai_requests" if research else "ai_requests"
        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if research:
                from backend.research_state import configuration, research_window
                session = research_window(conn, session_id, now)
                if not session:
                    raise ProviderError("No active research request window")
                policy = configuration(session)
            else:
                session = active_session_row(conn)
                if not session or session["id"] != session_id or session["state"] != "ACTIVE" or now >= entry_cutoff(session):
                    raise ProviderError("No active AI request window")
                policy = settings_of(session)
            calls, current = conn.execute(f"""SELECT COUNT(*),COALESCE(SUM(COALESCE(estimated_microusd,reserved_microusd)),0)
                                               FROM {table} WHERE session_id=?""", (session_id,)).fetchone()
            daily, monthly = conn.execute("""SELECT COALESCE(SUM(CASE WHEN day=? THEN
                 COALESCE(estimated_microusd,reserved_microusd) ELSE 0 END),0),
                 COALESCE(SUM(COALESCE(estimated_microusd,reserved_microusd)),0)
                 FROM combined_ai_requests WHERE day LIKE ?""", (day, day[:7] + "%")).fetchone()
            task = conn.execute("""SELECT id,state,expires,lease_until,payload,payload->>'reserved_ai_calls' AS remaining
                                   FROM research_tasks WHERE id=? AND session_id=?""",
                                (work.partition(":")[0], session_id)).fetchone() if work and not research else None
            if task and (task["state"] != "running" or min(task["expires"], task["lease_until"] or 0) <= now or task["remaining"] == 0):
                raise ProviderError("Candidate AI reservation expired or exhausted")
            protected = held_ai_calls(conn, session_id, now, task["id"] if task else None) if not research else 0
            if (calls + protected >= policy.ai_calls or (reserved and any(
                spent + reserved > int(limit * 1_000_000) for spent, limit in (
                    (current, policy.ai_paid_usd), (daily, policy.ai_daily_usd), (monthly, policy.ai_monthly_usd)
                )
            ))):
                raise ProviderError("Session or account AI budget exceeded")
            if task and task["remaining"] is not None:
                payload = json.loads(task["payload"])
                started = set(payload.get("started_ai_roles", []))
                required = set(payload.get("required_ai_roles", []))
                if task["remaining"] - 1 < len(required - started - {agent}):
                    raise ProviderError("Candidate AI budget reserves remaining first attempts for other specialists")
                conn.execute("""UPDATE research_tasks SET payload=json_set(payload,'$.reserved_ai_calls',?, '$.started_ai_roles',json(?))
                                WHERE id=?""", (task["remaining"] - 1, json.dumps(sorted(started | {agent})), task["id"]))
            conn.execute(f"""INSERT INTO {table}(id,session_id,agent,symbol,provider,day,state,reserved_microusd,started)
                            VALUES(?,?,?,?,?,?,'RESERVED',?,?)""",
                         (identifier, session_id, agent, symbol, name, day, reserved, now))
        return identifier

    def finish_request(self, store, identifier, state, before, inbound=None, outbound=None,
                       cached=None, reasoning=None, cost=None, *, research=False):
        if not identifier:
            return
        with store.connect() as conn:
            table = "research_ai_requests" if research else "ai_requests"
            conn.execute(f"""UPDATE {table} SET state=?,input_tokens=?,output_tokens=?,cached_tokens=?,
                            reasoning_tokens=?,estimated_microusd=?,latency_ms=? WHERE id=?""",
                         (state, inbound, outbound, cached, reasoning, cost, round((perf_counter() - before) * 1000), identifier))

    def refund_candidate_slot(self, store, session_id, work, *, now=None) -> bool:
        if not session_id or not work:
            return False
        now = int(time()) if now is None else int(now)
        task_id = work.partition(":")[0]
        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            session = active_session_row(conn)
            if not session or session["id"] != session_id or session["state"] != "ACTIVE":
                return False
            task = conn.execute(
                "SELECT id,state,expires,lease_until,payload FROM research_tasks WHERE id=? AND session_id=?",
                (task_id, session_id),
            ).fetchone()
            if not task or task["state"] != "running" or min(task["expires"], task["lease_until"] or 0) <= now:
                return False
            payload = json.loads(task["payload"])
            reserved = payload.get("reserved_ai_calls")
            refunds = int(payload.get("failover_refunds", 0))
            if reserved is None or refunds >= MAX_CANDIDATE_FAILOVER_REFUNDS:
                return False
            calls = conn.execute("SELECT COUNT(*) FROM ai_requests WHERE session_id=?", (session_id,)).fetchone()[0]
            held = held_ai_calls(conn, session_id, now)
            if calls + held >= settings_of(session).ai_calls:
                return False
            conn.execute(
                "UPDATE research_tasks SET payload=json_set(payload,'$.reserved_ai_calls',?,'$.failover_refunds',?) WHERE id=?",
                (int(reserved) + 1, refunds + 1, task["id"]),
            )
            return True

    async def complete(self, store, name, prompt, evidence, max_tokens=400, model=None,
                       *, session_id=None, research_id=None, agent=None, model_config=None, json_mode=False, output_schema=None, work=None):
        config = model_config or config_for(store, name)
        model = model or config.model
        if not config.enabled or not model:
            raise ProviderError("The selected provider and model are unavailable")
        if name == "ollama" and model_config is not None:
            installed = await self.installed_models(config)
            if model not in {item["name"] for item in installed}:
                raise ProviderError("The selected model is not installed locally", 404)
        raw = json.dumps(evidence, ensure_ascii=True, separators=(",", ":"))
        inbound_max = len((prompt + raw).encode()) + 128
        maximum = inbound_max + max_tokens
        before = perf_counter()
        authorization = research_id or session_id
        research = bool(research_id)
        request_id = self.reserve_session(store, authorization, agent or "Unknown", evidence.get("symbol", ""),
                                          name, config, inbound_max, max_tokens, research=research, work=work) if authorization else None
        try:
            usage_id = self.reserve(store, name, config, maximum)
        except ProviderError:
            self.finish_request(store, request_id, "DEFERRED", before, cost=0, research=research)
            if request_id and not research and work:
                self.refund_candidate_slot(store, session_id, work)
            raise
        local_native = name == "ollama" and model_config is not None
        if local_native:
            body = {"model": model, "stream": False, "keep_alive": "5m",
                    "messages": [{"role": "system", "content": prompt}, {"role": "user", "content": raw}],
                    "options": {"num_predict": max_tokens}}
            if json_mode:
                body["format"] = "json"
            path = "/api/chat"
        elif name == "anthropic":
            body = {"model": model, "max_tokens": max_tokens, "system": prompt,
                    "messages": [{"role": "user", "content": raw}]}
            path = "/messages"
        else:
            body = {"model": model, "max_tokens": max_tokens,
                    "messages": [{"role": "system", "content": prompt}, {"role": "user", "content": raw}]}
            if name == "openai":
                body["max_completion_tokens"] = body.pop("max_tokens")
            if json_mode:
                groq_structured = name == "groq" and model in {"openai/gpt-oss-20b", "openai/gpt-oss-120b", "qwen/qwen3.8-27b"}
                gemini_structured = name == "gemini" and model.startswith(("gemini-3.", "gemini-3-", "gemini-4-"))
                gemini_gemma = name == "gemini" and model.startswith("gemma-")
                if output_schema and (groq_structured or gemini_structured or name == "compatible" and local_inference(name, config)):
                    body["response_format"] = {"type": "json_schema", "json_schema": {
                        "name": "nexus_response", "strict": True, "schema": output_schema}}
                    if groq_structured:
                        body["reasoning_effort"] = "low"
                        body["max_tokens"] = max(int(max_tokens), 560)
                    elif gemini_structured:
                        if "-lite" not in model:
                            body["reasoning_effort"] = "low"
                            body["max_tokens"] = max(int(max_tokens), 1200)
                        else:
                            body["max_tokens"] = max(int(max_tokens), 560)
                else:
                    body["response_format"] = {"type": "json_object"}
                    if name == "groq" and model == "qwen/qwen3.8-27b":
                        body["max_tokens"] = max(int(max_tokens), 560)
                    elif gemini_structured and "-lite" not in model:
                        body["reasoning_effort"] = "low"
                        body["max_tokens"] = max(int(max_tokens), 1200)
                    elif gemini_structured and "-lite" in model:
                        body["max_tokens"] = max(int(max_tokens), 520)
                    elif gemini_gemma:
                        body["max_tokens"] = max(int(max_tokens), 700)
                    elif name == "openrouter":
                        body["max_tokens"] = max(int(max_tokens), 560)
            else:
                if name == "gemini" and model.startswith(("gemini-3.", "gemini-3-", "gemini-4-")) and "-lite" not in model:
                    body["reasoning_effort"] = "low"
                elif name == "groq" and model in {"openai/gpt-oss-20b", "openai/gpt-oss-120b"}:
                    body["reasoning_effort"] = "low"
            path = "/chat/completions"
        options = {"native": True} if local_native else {}
        if request_id:
            request_table = "research_ai_requests" if research else "ai_requests"

            def record_dispatch():
                with store.connect() as conn:
                    conn.execute(f"UPDATE {request_table} SET dispatched_at=unixepoch() WHERE id=?", (request_id,))
            options["on_dispatch"] = record_dispatch
        try:
            data = await self.request(name, config, path, body, store=store, key_tier="free", role=agent, **options)
        except ProviderError as error:
            if model and (name, model) in self.rate_limits:
                persist_rate_limit(store, name, model, self.rate_limits[(name, model)])
            used_strict_schema = (
                name in {"groq", "gemini"}
                and isinstance(body.get("response_format"), dict)
                and body["response_format"].get("type") == "json_schema"
            )
            used_gemma_json = (
                name == "gemini"
                and model.startswith("gemma-")
                and isinstance(body.get("response_format"), dict)
                and body["response_format"].get("type") == "json_object"
                and error.status == 400
            )
            if used_strict_schema and error.kind == "invalid_schema":
                fallback_body = {**body, "response_format": {"type": "json_object"}}
                try:
                    data = await self.request(name, config, path, fallback_body, store=store, key_tier="free", role=agent, **options)
                except (ProviderError, asyncio.CancelledError):
                    self.release_usage(store, usage_id)
                    self.finish_request(store, request_id, "FAILED_OR_INTERRUPTED", before, research=research)
                    if request_id and not research and work:
                        self.refund_candidate_slot(store, session_id, work)
                    raise
            elif used_gemma_json:
                fallback_body = {k: v for k, v in body.items() if k != "response_format"}
                try:
                    data = await self.request(name, config, path, fallback_body, store=store, key_tier="free", role=agent, **options)
                except (ProviderError, asyncio.CancelledError):
                    self.release_usage(store, usage_id)
                    self.finish_request(store, request_id, "FAILED_OR_INTERRUPTED", before, research=research)
                    if request_id and not research and work:
                        self.refund_candidate_slot(store, session_id, work)
                    raise
            else:
                self.release_usage(store, usage_id)
                self.finish_request(store, request_id, "FAILED_OR_INTERRUPTED", before, research=research)
                if request_id and not research and work:
                    self.refund_candidate_slot(store, session_id, work)
                raise
        except asyncio.CancelledError:
            self.release_usage(store, usage_id)
            self.finish_request(store, request_id, "FAILED_OR_INTERRUPTED", before, research=research)
            if request_id and not research and work:
                self.refund_candidate_slot(store, session_id, work)
            raise
        if model and (name, model) in self.rate_limits:
            persist_rate_limit(store, name, model, self.rate_limits[(name, model)])
        try:
            usage = data.get("usage") or {}
            if local_native:
                answer = data["message"]["content"]
                inbound, outbound = data.get("prompt_eval_count"), data.get("eval_count")
            elif name == "anthropic":
                answer = "".join(item["text"] for item in data["content"] if item.get("type") == "text")
                inbound, outbound = usage.get("input_tokens"), usage.get("output_tokens")
            else:
                choice = data["choices"][0]
                message = choice["message"]
                raw_content = message.get("content")
                if isinstance(raw_content, list):
                    answer = "".join(
                        part.get("text", "") for part in raw_content
                        if isinstance(part, dict) and part.get("type") in (None, "text") and isinstance(part.get("text"), str)
                    )
                else:
                    answer = raw_content
                inbound, outbound = usage.get("prompt_tokens"), usage.get("completion_tokens")
                if (answer is None or (isinstance(answer, str) and not answer.strip())):
                    finish_reason = choice.get("finish_reason")
                    comp_details = usage.get("completion_tokens_details") or {}
                    reasoning_tokens = comp_details.get("reasoning_tokens") if isinstance(comp_details, dict) else 0
                    has_reasoning = bool(message.get("reasoning") or message.get("reasoning_content") or (reasoning_tokens and reasoning_tokens > 0))
                    if finish_reason == "length" and has_reasoning:
                        self.release_usage(store, usage_id)
                        self.finish_request(store, request_id, "INVALID_RESPONSE", before, research=research)
                        raise ProviderError(
                            "Reasoning output exhausted max_tokens before producing content",
                            422, scope="model", kind="reasoning_truncated",
                        )
            if not isinstance(answer, str):
                raise ValueError
            if json_mode:
                answer = _strip_json_fence(answer)
        except ProviderError:
            raise
        except (KeyError, ValueError, IndexError, TypeError, AttributeError):
            self.release_usage(store, usage_id)
            self.finish_request(store, request_id, "INVALID_RESPONSE", before, research=research)
            raise ProviderError("Invalid provider response shape", 502, scope="model", kind="invalid_response") from None
        if isinstance(inbound, int) and isinstance(outbound, int) and min(inbound, outbound) >= 0:
            cost = (config.input_usd_per_million * inbound + config.output_usd_per_million * outbound) / 1_000_000
            self.settle_usage(store, usage_id, inbound + outbound, cost)
            input_details = usage.get("prompt_tokens_details") or {}
            output_details = usage.get("completion_tokens_details") or {}
            self.finish_request(store, request_id, "COMPLETED", before, inbound, outbound,
                                input_details.get("cached_tokens") if isinstance(input_details, dict) else None,
                                output_details.get("reasoning_tokens") if isinstance(output_details, dict) else None,
                                round(cost * 1_000_000), research=research)
        else:
            self.release_usage(store, usage_id)
            self.finish_request(store, request_id, "USAGE_NOT_REPORTED", before, research=research)
        return answer
