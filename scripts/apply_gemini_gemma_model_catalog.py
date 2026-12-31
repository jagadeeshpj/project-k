"""Register the verified Gemini + Gemma + Local Qwen/Ollama model catalog safely.

Defaults to --dry-run (strictly read-only against sqlite?mode=ro).
Pass --apply to persist changes (with audit log entry) on the target DB.
Initial activation policy:
  - ENABLED: gemini-3.5-flash-lite (priority 1), gemini-3.1-flash-lite (priority 2)
  - PRESERVED: existing gemini-3.5-flash (priority 3) and existing Groq/OpenRouter profiles
  - DISABLED until individually benchmarked: gemini-3-flash-preview, gemini-3.8-flash,
    gemini-4-hydrogen, gemma-4-26b-a4b-it, gemma-4-31b-it, compatible/nexus-local-qwen, Ollama
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
from pathlib import Path

from backend.ai_providers import Providers, config_for
from backend.ai_router import ModelProfile, RouterSettings
from backend.core import Store

VERIFIED_CATALOG: tuple[dict, ...] = (
    # Active verified free Gemini models
    {"provider": "gemini", "model": "gemini-3.5-flash-lite", "enabled": True, "tier": "free", "complex": True, "json_mode": True, "context_tokens": 32768, "daily_requests": 1000, "priority": 1},
    {"provider": "gemini", "model": "gemini-3.1-flash-lite", "enabled": True, "tier": "free", "complex": True, "json_mode": True, "context_tokens": 32768, "daily_requests": 1000, "priority": 2},
    # Existing gemini-3.5-flash (keep current enabled flag if already registered; otherwise disabled)
    {"provider": "gemini", "model": "gemini-3.5-flash", "enabled": False, "preserve_enabled": True, "tier": "free", "complex": True, "json_mode": True, "context_tokens": 32768, "daily_requests": 1000, "priority": 3},
    # Disabled pending individual benchmarks
    {"provider": "gemini", "model": "gemini-3-flash-preview", "enabled": False, "tier": "free", "complex": True, "json_mode": True, "context_tokens": 32768, "daily_requests": 500, "priority": 4},
    {"provider": "gemini", "model": "gemini-3.8-flash", "enabled": False, "tier": "free", "complex": True, "json_mode": True, "context_tokens": 32768, "daily_requests": 500, "priority": 5},
    {"provider": "gemini", "model": "gemini-4-hydrogen", "enabled": False, "tier": "free", "complex": True, "json_mode": True, "context_tokens": 32768, "daily_requests": 500, "priority": 6},
    {"provider": "gemini", "model": "gemma-4-26b-a4b-it", "enabled": False, "tier": "free", "complex": False, "json_mode": True, "context_tokens": 16384, "daily_requests": 500, "priority": 7},
    {"provider": "gemini", "model": "gemma-4-31b-it", "enabled": False, "tier": "free", "complex": True, "json_mode": True, "context_tokens": 16384, "daily_requests": 500, "priority": 8},
    # Local LM Studio Qwen (disabled until local server is online & benchmarked)
    {"provider": "compatible", "model": "nexus-local-qwen", "enabled": False, "tier": "free", "complex": True, "json_mode": True, "context_tokens": 6144, "daily_requests": 50, "priority": 9},
)


def _discover_ollama_models(db_path: str) -> list[dict]:
    try:
        store = Store(db_path)
        cfg = config_for(store, "ollama")
        providers = Providers()
        inst = asyncio.run(providers.installed_models(cfg, refresh=True))
    except Exception:
        return []
    out = []
    for idx, item in enumerate(inst or []):
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        out.append({
            "provider": "ollama",
            "model": name,
            "enabled": False,
            "tier": "free",
            "complex": False,
            "json_mode": True,
            "context_tokens": 8192,
            "daily_requests": 200,
            "priority": 10 + idx,
        })
    return out


def compute_catalog_plan(db_path: str, *, include_ollama: bool = False) -> dict:
    uri = f"file:{Path(db_path).resolve()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        row = conn.execute("SELECT value FROM settings WHERE key='ai_router'").fetchone()
    finally:
        conn.close()
    current = RouterSettings.model_validate_json(row[0]) if row and row[0] else RouterSettings()
    by_key = {(p.provider, p.model): p for p in current.profiles}
    before_profiles = [p.model_dump() for p in current.profiles]

    specs = list(VERIFIED_CATALOG)
    if include_ollama:
        specs.extend(_discover_ollama_models(db_path))

    changes = []
    new_profiles_map = dict(by_key)
    for spec in specs:
        key = (spec["provider"], spec["model"])
        existing = by_key.get(key)
        enabled = existing.enabled if (existing is not None and spec.get("preserve_enabled")) else spec["enabled"]
        daily_req = existing.daily_requests if (existing is not None and spec.get("preserve_enabled")) else spec["daily_requests"]
        updated = ModelProfile(
            provider=spec["provider"],
            model=spec["model"],
            enabled=enabled,
            tier=spec["tier"],
            complex=spec["complex"],
            json_mode=spec["json_mode"],
            context_tokens=spec["context_tokens"],
            daily_requests=daily_req,
            priority=spec["priority"],
            input_rate=0.0,
            output_rate=0.0,
        )
        new_profiles_map[key] = updated
        if existing is None:
            changes.append({"action": "ADD", "model": f"{key[0]}/{key[1]}", "enabled": updated.enabled, "priority": updated.priority, "daily_requests": updated.daily_requests})
        elif existing.model_dump() != updated.model_dump():
            changes.append({
                "action": "UPDATE",
                "model": f"{key[0]}/{key[1]}",
                "before": {"enabled": existing.enabled, "priority": existing.priority, "complex": existing.complex, "daily_requests": existing.daily_requests},
                "after": {"enabled": updated.enabled, "priority": updated.priority, "complex": updated.complex, "daily_requests": updated.daily_requests},
            })

    ordered_profiles = sorted(
        new_profiles_map.values(),
        key=lambda p: (p.priority, p.provider, p.model),
    )
    after_settings = current.model_copy(update={"profiles": ordered_profiles})
    return {
        "before_profiles": before_profiles,
        "after_settings": after_settings,
        "changes": changes,
    }


def apply_catalog(db_path: str, *, include_ollama: bool = False, dry_run: bool = True) -> dict:
    plan = compute_catalog_plan(db_path, include_ollama=include_ollama)
    result = {
        "db": str(db_path),
        "dry_run": dry_run,
        "before_count": len(plan["before_profiles"]),
        "after_count": len(plan["after_settings"].profiles),
        "changes": plan["changes"],
    }
    if not dry_run:
        store = Store(db_path)
        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT OR REPLACE INTO settings(key,value) VALUES('ai_router',?)",
                (plan["after_settings"].model_dump_json(),),
            )
            store.audit("gemini_gemma_catalog_applied", {"changes": len(plan["changes"]), "include_ollama": include_ollama}, conn)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="Register verified Gemini + Gemma + local model catalog")
    parser.add_argument("--db", default="data/nexus.db")
    parser.add_argument("--include-ollama", action="store_true")
    parser.add_argument("--apply", action="store_true", help="Persist changes (default is read-only --dry-run)")
    args = parser.parse_args()
    out = apply_catalog(args.db, include_ollama=args.include_ollama, dry_run=not args.apply)
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
