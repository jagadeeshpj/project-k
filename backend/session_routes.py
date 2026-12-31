"""On-demand startup validation and shutdown preparation."""

import asyncio
import json
import threading
from pathlib import Path
import shutil
from time import monotonic, time

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from typing import Literal

from backend.ai_providers import ProviderError, config_for
from backend.core import snapshot
from backend.engine import REVIEW_REQUEST_SLOTS, ROLES, engine_config, local_evidence_required
from backend.lifecycle import (SessionSettings, active_session, authorize, checkpoint, day_key, entry_cutoff,
                               finish_session, memories, prepare_idle_shutdown, reconcile, transition,
                               update_session_ai_calls)
from backend.recovery import RecoverySettings, backup, index_backups, recovery_settings, restore_isolated
from backend.research_state import current_research
from backend.upstox import MarketError, load_settings
from backend.upstox_routes import localhost_settings


class SessionCommand(BaseModel):
    action: Literal["pause", "resume", "extend", "end"]
    minutes: int = Field(30, ge=1, le=180)


class SessionBudgetUpdate(BaseModel):
    ai_calls: int = Field(..., ge=1, le=5000)
    update_default: bool = True


_LEARNING_TICK_LOCK = threading.Lock()


class SessionService:
    def __init__(self, market, providers, ai_router):
        self.market = market
        self.providers = providers
        self.ai_router = ai_router
        self.backup_lock = asyncio.Lock()
        self.start_lock = asyncio.Lock()
        self.started = monotonic()
        self.backup_retry_after = 0

    async def create(self, store, settings, fixture):
        async with self.start_lock:
            if active_session(store):
                raise ValueError("End the active session first")
            now = int(time())
            fresh = {}
            if fixture:
                close = now + 8 * 3600
            else:
                settings = settings.model_copy(update={"strict_cash_hours": True})
                if any((settings.ai_paid_usd, settings.ai_daily_usd, settings.ai_monthly_usd)):
                    raise ValueError("Trading sessions use free/local inference with a USD 0 cap")
                config = load_settings(store)
                if not config.enabled:
                    raise ValueError("Configure and connect Upstox before starting")
                if self.market.connection in {"DISCONNECTED", "AUTH_FAILED"}:
                    await self.market.change_connection(config)
                if settings.symbols:
                    with store.connect() as conn:
                        held = [row[0] for row in conn.execute("SELECT symbol FROM managed_positions")]
                    self.market.prioritize([*held, *settings.symbols])
                    for attempt in range(5):
                        current, _ = self.market.quote_snapshot()
                        if any(current.get(symbol, {}).get("source") == "LIVE" for symbol in settings.symbols):
                            break
                        if attempt < 4:
                            await asyncio.sleep(.5)
                quotes, _ = self.market.quote_snapshot()
                fresh = {symbol: row for symbol, row in quotes.items()
                         if row["source"] == "LIVE" and row["segment"] in {"NSE_EQ", "BSE_EQ"}}
                if not fresh or settings.symbols and not any(symbol in fresh for symbol in settings.symbols):
                    raise ValueError("Wait for fresh Upstox equity data in the selected universe")
                venues = ({("BSE" if symbol.startswith("BSE:") else "NSE") for symbol in settings.symbols}
                          if settings.symbols else {row["segment"].split("_")[0] for row in fresh.values()})
                probe_symbols = (
                    [name for name in settings.symbols if name in fresh][:5]
                    if settings.symbols
                    else [name for name, _ in sorted(fresh.items(), key=lambda kv: -(float(kv[1].get("volume") or 0)))[:5]]
                )

                async def _probe_candle(cand):
                    try:
                        return cand, await run_in_threadpool(self.market.candles, config, cand, "5m")
                    except MarketError:
                        return cand, None

                timings_and_candles = await asyncio.gather(
                    run_in_threadpool(self.market.get, config, "/v2/market/timings/" + day_key(now)),
                    *(_probe_candle(cand) for cand in probe_symbols),
                )
                timings = timings_and_candles[0]
                closes = {item["exchange"]: item["end_time"] // 1000 for item in timings
                          if item.get("exchange") in venues and 0 < item["start_time"] <= now * 1000 < item["end_time"]}
                if closes.keys() != venues:
                    raise ValueError("Official cash market timing is unavailable or closed")
                close = min(closes.values())
                symbol = None
                bars = None
                for cand, cand_bars in timings_and_candles[1:]:
                    if cand_bars and now - cand_bars[-1]["time"] <= 900:
                        symbol, bars = cand, cand_bars
                        break
                if not symbol or not bars:
                    raise ValueError("Recent intraday history is unavailable")
                key = await run_in_threadpool(self.market.symbol_key, config, symbol)
                await run_in_threadpool(self.market.get, config, "/v2/news",
                                        {"category": "instrument_keys", "instrument_keys": key, "page_size": 5})
                if settings.mode == "paper" and settings.ai_calls < REVIEW_REQUEST_SLOTS:
                    raise ValueError("An autonomous paper session needs seven AI requests for five analysts and retry headroom")
                if settings.ai_calls >= len(ROLES):
                    await self.check_models(store, settings)
            return await run_in_threadpool(authorize, store, settings, close, quotes=fresh)

    async def check_models(self, store, settings):
        policy = engine_config(store)
        requested = {}
        by_provider = {}
        for role in ROLES:
            provider = policy.agent_providers.get(role, policy.provider)
            model = policy.agent_models.get(role) or config_for(store, provider).model
            routes = self.ai_router.ranked(store, role, 1024, session={"settings": settings.model_dump_json()},
                                           preferred=f"{provider}/{model}" if model else None,
                                           local_only=local_evidence_required(policy, role))
            requested[role] = [(route.profile.provider, route.profile.model) for route in routes]
            by_provider.update((route.profile.provider, route.config) for route in routes)
        names = list(by_provider)
        availability = await asyncio.gather(*(self.session_discovery(name, by_provider[name]) for name in names))
        online = {name: {m.removeprefix("models/") if name == "gemini" else m for m in item}
                  for name, item in zip(names, availability)}
        missing = [role for role, routes in requested.items() if not any(
            (model.removeprefix("models/") if provider == "gemini" else model) in online[provider]
            for provider, model in routes)]
        if missing and settings.mode == "paper":
            raise ValueError("No verified available model for " + ", ".join(missing) + ". Check AI Router or use monitor-only mode.")

    async def session_discovery(self, name, config):
        try:
            async with asyncio.timeout(8):
                return await self.providers.models(name, config)
        except (ProviderError, TimeoutError):
            return []

    async def make_backup(self, store, label):
        async with self.backup_lock:
            config = recovery_settings(store)
            result = await run_in_threadpool(backup, store.path, keep=config.retain_backups,
                                             min_free_mb=config.min_free_mb, label=label)
            await run_in_threadpool(checkpoint, store, "backup", "VERIFIED", result)
            return result

    def status(self, store):
        current = active_session(store)
        now = int(time())
        with store.connect() as conn:
            baseline = conn.execute("SELECT value FROM settings WHERE key='session_defaults'").fetchone()
            prepared = conn.execute("SELECT value FROM settings WHERE key='shutdown_prepared'").fetchone()
            account = reconcile(conn)
            research = current_research(conn)
            research_active = bool(research and now < research["expires"])
            past = [dict(row) for row in conn.execute("SELECT * FROM trading_sessions ORDER BY started DESC,rowid DESC LIMIT 15")]
            checkpoints = [dict(row) for row in conn.execute("SELECT * FROM worker_checkpoints ORDER BY worker")]
            tasks = dict(conn.execute("SELECT state,COUNT(*) FROM research_tasks GROUP BY state"))
            daily = conn.execute("SELECT COALESCE(SUM(realized_paise),0) FROM orders WHERE trading_day=?", (day_key(now),)).fetchone()[0]
            cache_entries = conn.execute("SELECT COUNT(*) FROM research_cache WHERE expires>?", (now,)).fetchone()[0]
            cache_usage = dict(conn.execute("SELECT result,total FROM research_cache_usage"))
            memory_count = conn.execute("SELECT COUNT(*) FROM agent_memory").fetchone()[0]
            realized, fills = conn.execute("SELECT COALESCE(SUM(realized_paise),0), COUNT(*) FROM orders WHERE session_id=?",
                                          (current["id"] if current else None,)).fetchone()
        verified = next((row for row in checkpoints if row["worker"] == "shutdown"), None)
        latest = past[0] if past else None
        readiness = "NOT_REQUESTED"
        if prepared and prepared[0] == "true":
            if account["unresolved"] or account["positions"] or research_active:
                readiness = "BLOCKED"
            else:
                readiness = "READY" if verified and verified["state"] == "READY" else "PREPARING"
        quotes, _ = self.market.quote_snapshot()
        portfolio = snapshot(store, quotes)
        opening_equity = None
        if current:
            opening = json.loads(current["opening"])
            opening_equity = opening.get("equity_paise") if opening["positions"] else opening["cash_paise"]
        cache_hits = cache_usage.get("hit", 0)
        cache_calls = cache_hits + cache_usage.get("miss", 0)
        from backend.funnel_optimization import detect_session_config_drift, effective_session_defaults

        with store.connect() as conn:
            eff_defaults = effective_session_defaults(conn)
            cfg_drift = detect_session_config_drift(conn, current)
        return {
            "defaults": (SessionSettings.model_validate_json(baseline[0]) if baseline else SessionSettings()).model_dump(mode="json"),
            "effective_defaults": eff_defaults,
            "config_drift": cfg_drift,
            "active": {**current, "entry_cutoff": entry_cutoff(current), "settings": json.loads(current["settings"])}
            if current else None, "recent": past, "state": ("WIND_DOWN" if current["state"] == "ACTIVE" and
            now >= entry_cutoff(current) else current["state"]) if current else "IDLE",
            "now": now, "daily_realized_paise": daily, "session_realized_paise": realized, "fills": fills,
            "session_marked_paise": (round(portfolio["equity"] * 100) - opening_equity)
            if opening_equity is not None and portfolio["equity"] is not None else None,
            "memory_records": memory_count, "cache_entries": cache_entries, "cache_hits": cache_hits,
            "cache_hit_ratio": cache_hits / cache_calls if cache_calls else None,
            "review_cache_hits": cache_usage.get("review_hit", 0), "review_cache_misses": cache_usage.get("review_miss", 0),
            "open_positions": account["positions"], "unresolved": account["unresolved"],
            "shutdown": readiness, "research_active": research_active, "last_session": latest["id"] if latest else None,
            "checkpoints": checkpoints, "tasks": tasks, "database_bytes": Path(store.path).stat().st_size,
            "free_mb": shutil.disk_usage(Path(store.path).resolve().parent).free // 1024 ** 2,
            "uptime_seconds": int(monotonic() - self.started),
        }

    async def worker(self, store, shutdown):
        last_maintained = 0
        last_advisory_learning = int(time())
        while not shutdown.is_set():
            try:
                active_work, prepared = await run_in_threadpool(worker_probe, store)
                ended = await run_in_threadpool(finish_session, store) if active_work else None
                if ended:
                    await run_in_threadpool(checkpoint, store, "session", "ENDED", {"id": ended})
                now = int(time())
                if now - last_maintained >= 30:
                    last_maintained = now
                    with store.connect() as conn:
                        if conn.execute("SELECT 1 FROM research_cache WHERE expires<=? LIMIT 1", (now,)).fetchone():
                            conn.execute("DELETE FROM research_cache WHERE expires<=?", (now,))
                    await run_in_threadpool(passive_checkpoint, store)
                if now - last_advisory_learning >= 300:
                    last_advisory_learning = now
                    eng = getattr(self, "engine", None)
                    eng_busy = bool(getattr(eng, "active", None))
                    if not eng_busy and _LEARNING_TICK_LOCK.acquire(blocking=False):
                        try:
                            from backend.learning.ai_invoker import build_free_only_ai_invoker
                            from backend.learning.distributed_learning import run_distributed_learning_cycle
                            from backend.learning.outcome_worker import evaluate_matured_outcomes
                            from backend.learning.pipeline_bridge import run_learning_pipeline_bridge
                            from backend.learning.scheduler import is_market_hours_ist, run_learning_job
                            from backend.lifecycle import day_key

                            invoker = build_free_only_ai_invoker(
                                store,
                                providers=getattr(self, "providers", None),
                                ai_router=getattr(self, "ai_router", None),
                            )

                            def _advisory_tick():
                                evaluate_matured_outcomes(store, now_ts=now, max_rows=200)
                                run_learning_pipeline_bridge(store, now_ts=now, run_validation=True, limit=200)
                                run_distributed_learning_cycle(
                                    store,
                                    ai_invoke=invoker,
                                    advisory_mode=True,
                                    engine_busy=bool(getattr(eng, "active", None)),
                                    rate_buckets=getattr(eng, "rate_buckets", None),
                                    now_ts=now,
                                )

                            await run_in_threadpool(_advisory_tick)

                            # Once-daily automatic post-close batch run after 15:30 IST (recorded in learning_runs).
                            if not is_market_hours_ist(now):
                                today_ist = day_key(now)
                                already_ran = False
                                with store.connect() as conn:
                                    rows = conn.execute(
                                        "SELECT started_at FROM learning_runs WHERE job_type='post_close_e2e' ORDER BY started_at DESC LIMIT 5"
                                    ).fetchall()
                                    already_ran = any(r[0] is not None and day_key(float(r[0])) == today_ist for r in rows)
                                if not already_ran:
                                    def _post_close(_ctx):
                                        ev = evaluate_matured_outcomes(store, now_ts=now, max_rows=500)
                                        br = run_learning_pipeline_bridge(store, now_ts=now, run_validation=True, limit=500)
                                        dl = run_distributed_learning_cycle(
                                            store,
                                            ai_invoke=invoker,
                                            advisory_mode=False,
                                            rate_buckets=getattr(eng, "rate_buckets", None),
                                            now_ts=now,
                                        )
                                        return {"outcomes": ev, "bridge": br, "distributed": {k: dl.get(k) for k in ("ran", "deterministic_completed", "ai_completed", "ai_failed", "queued_next_window")}, "ai_calls_used": int(dl.get("ai_completed") or 0)}

                                    await run_in_threadpool(
                                        run_learning_job,
                                        store,
                                        "post_close_e2e",
                                        _post_close,
                                        inputs={"trigger": "scheduled_post_close", "day_ist": today_ist},
                                        ai_calls_needed=0,
                                        rate_buckets=getattr(eng, "rate_buckets", None),
                                        now_ts=now,
                                    )
                        except Exception:
                            pass
                        finally:
                            _LEARNING_TICK_LOCK.release()
                # status() reconciles the whole ledger; only a prepared shutdown can need it here.
                status = await run_in_threadpool(self.status, store) if prepared else {"active": True, "shutdown": None}
                if not status["active"] and status["shutdown"] == "PREPARING" and now >= self.backup_retry_after:
                    async with self.start_lock:
                        status = await run_in_threadpool(self.status, store)
                        if not status["active"] and status["shutdown"] == "PREPARING":
                            self.backup_retry_after = now + 60
                            record = await self.make_backup(store, "shutdown")
                            if self.market.enabled:
                                market = load_settings(store)
                                await self.market.change_connection(market.model_copy(update={"enabled": False}))
                            await run_in_threadpool(checkpoint, store, "shutdown", "READY", {"backup": record["name"]})
                config = recovery_settings(store)
                if config.backup_hours and now >= self.backup_retry_after:
                    items = await run_in_threadpool(index_backups, store.path)
                    if not items or now - items[0]["created"] >= config.backup_hours * 3600:
                        self.backup_retry_after = now + 60
                        await self.make_backup(store, "scheduled")
            except Exception as error:
                await run_in_threadpool(checkpoint, store, "maintenance", "DEGRADED", {"error": type(error).__name__})
            try:
                await asyncio.wait_for(shutdown.wait(), timeout=3)
            except TimeoutError:
                pass


def worker_probe(store):
    """Read-only idle check: (session or rotation needs finish_session, shutdown prepared)."""
    with store.connect() as conn:
        work = conn.execute("""SELECT 1 FROM trading_sessions WHERE state IN ('ACTIVE','PAUSED','ENDING')
            UNION ALL SELECT 1 FROM paper_rotations WHERE status IN ('EXIT_RESERVED','PROCEEDS_RESERVED') LIMIT 1""").fetchone()
        prepared = conn.execute("SELECT value FROM settings WHERE key='shutdown_prepared'").fetchone()
    return bool(work), bool(prepared and prepared[0] == "true")


def passive_checkpoint(store):
    with store.connect() as conn:
        conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()


def session_router(service, current_store, fixture):
    router = APIRouter()

    @router.get("/api/sessions")
    def view(request: Request):
        localhost_settings(request)
        return service.status(current_store())

    @router.post("/api/sessions")
    async def start(settings: SessionSettings, request: Request):
        localhost_settings(request)
        try:
            identifier = await service.create(current_store(), settings, fixture())
        except (ValueError, ProviderError, MarketError, TimeoutError) as error:
            raise HTTPException(409, str(error) or "Provider startup check timed out") from None
        return {"id": identifier}

    @router.post("/api/sessions/{identifier}/action")
    def action(identifier: str, command: SessionCommand, request: Request):
        localhost_settings(request)
        try:
            transition(current_store(), identifier, command.action, command.minutes)
        except ValueError as error:
            raise HTTPException(409, str(error)) from None
        return {"applied": True}

    @router.post("/api/sessions/{identifier}/budget")
    def update_budget(identifier: str, body: SessionBudgetUpdate, request: Request):
        localhost_settings(request)
        try:
            return update_session_ai_calls(
                current_store(),
                identifier,
                body.ai_calls,
                min_calls=REVIEW_REQUEST_SLOTS,
                update_default=body.update_default,
            )
        except ValueError as error:
            raise HTTPException(409, str(error)) from None

    @router.post("/api/recovery/prepare")
    async def prepare(request: Request):
        localhost_settings(request)
        store = current_store()
        async with service.start_lock:
            session = await run_in_threadpool(active_session, store)
            try:
                if session and session["state"] != "ENDING":
                    await run_in_threadpool(transition, store, session["id"], "end")
                else:
                    await run_in_threadpool(prepare_idle_shutdown, store)
            except ValueError:
                await run_in_threadpool(prepare_idle_shutdown, store)
        return await run_in_threadpool(service.status, store)

    @router.get("/api/memory")
    def memory(request: Request, symbol: str = Query("", max_length=54), agent: str = Query("", max_length=64),
               q: str = Query("", max_length=120), since: int | None = Query(None, ge=0)):
        localhost_settings(request)
        return memories(current_store(), symbol or None, agent or None, q or None, since)

    @router.get("/api/usage")
    def usage(request: Request):
        localhost_settings(request)
        day = day_key()
        with current_store().connect() as conn:
            records = conn.execute("""SELECT day,session_id,agent,symbol,provider,COUNT(*) AS calls,
                COUNT(CASE WHEN dispatched_at IS NOT NULL OR state IN ('COMPLETED','USAGE_NOT_REPORTED','INVALID_RESPONSE') THEN 1 END) AS dispatched,
                COUNT(CASE WHEN state IN ('COMPLETED','USAGE_NOT_REPORTED') THEN 1 END) AS responses,
                SUM(input_tokens) AS input_tokens,SUM(output_tokens) AS output_tokens,
                SUM(cached_tokens) AS cached_tokens,SUM(reasoning_tokens) AS reasoning_tokens,
                SUM(CASE WHEN state='COMPLETED' THEN 0 ELSE 1 END) AS incomplete_calls,
                SUM(COALESCE(estimated_microusd,reserved_microusd)) AS estimated_microusd,
                ROUND(AVG(latency_ms)) AS average_latency_ms
                FROM ai_requests WHERE day LIKE ? GROUP BY day,session_id,agent,symbol,provider
                ORDER BY day DESC LIMIT 300""", (day[:7] + "%",)).fetchall()
            totals = conn.execute("""SELECT CASE WHEN day=? THEN 'today' ELSE 'earlier' END AS period,
                COUNT(*) AS calls, COALESCE(SUM(input_tokens),0) AS input_tokens,
                COALESCE(SUM(output_tokens),0) AS output_tokens,
                COALESCE(SUM(cached_tokens),0) AS cached_tokens,
                SUM(COALESCE(estimated_microusd,reserved_microusd)) AS estimated_microusd
                FROM ai_requests WHERE day LIKE ? GROUP BY period""", (day, day[:7] + "%")).fetchall()
        return {"rows": [dict(row) for row in records], "totals": [dict(row) for row in totals]}

    @router.get("/api/recovery")
    def recovery_view(request: Request):
        localhost_settings(request)
        store = current_store()
        return {"settings": recovery_settings(store), "backups": index_backups(store.path)}

    @router.put("/api/recovery/settings")
    def update_recovery(config: RecoverySettings, request: Request):
        localhost_settings(request)
        store = current_store()
        with store.connect() as conn:
            conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('recovery_config',?)", (config.model_dump_json(),))
            store.audit("recovery_settings_updated", config.model_dump(mode="json"), conn)
        return config

    @router.post("/api/recovery/backup")
    async def create_backup(request: Request):
        localhost_settings(request)
        try:
            return await service.make_backup(current_store(), "manual")
        except (ValueError, OSError) as error:
            raise HTTPException(409, str(error)) from None

    @router.post("/api/recovery/verify/{name}")
    def verify_backup(name: str, request: Request):
        localhost_settings(request)
        try:
            result = restore_isolated(current_store().path, name)
        except (ValueError, OSError) as error:
            raise HTTPException(409, str(error)) from None
        return {"verified": True, "copy": result.name}

    return router
