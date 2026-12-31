import asyncio
import logging
import os
import re
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import date
from pathlib import Path
from time import monotonic, time
from traceback import extract_tb
from typing import Literal
from uuid import UUID
from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.concurrency import run_in_threadpool
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from backend import perf_log
from backend.backtest import BacktestRequest, run_backtest
from backend.ai_providers import Providers
from backend.ai_router import AIRouter
from backend.cash_equity_costs import BrokeragePlan, brokerage_for, paper_charges
from backend.activity import desktop_worker
from backend.activity_routes import activity_router, activity_worker
from backend.market_intelligence import MarketDiscovery
from backend.market_board import board_router
from backend.walkforward import strategy_router
from backend.core import (FEE_RATE, INSTRUMENTS, PAPER_BUY_CAP, EmergencyStopConfirmRequired, Store, consensus,
                          execute, paper_order_terms, set_paper_capital, snapshot, starting_capital_paise, utcnow)
from backend.terminal import INTERVALS, Preferences, candles, disk_status, preference_history, preferences, save_preferences, scanner_rows
from backend.upstox import INDEX_KEYS, MarketError, MarketSettings, UpstoxMarket, load_settings
from backend.upstox_routes import algo_data_router, localhost_settings, upstox_router
from backend.engine import Engine, engine_config
from backend.engine_routes import engine_router
from backend.guardian_routes import guardian_router
from backend.holdings import holdings_router
from backend.intelligence_routes import intelligence_router
from backend.intelligence_sources import IntelligenceWorker
from backend.lifecycle import active, active_session, day_key, entry_cutoff, guard_order_window, paise, recover, settings_of
from backend.recovery import DatabaseLock
from backend.research import ResearchService, research_router
from backend.investment import investment_router, ipo_worker
from backend.research_state import ResearchSettings, begin as begin_research, recover_research
from backend.session_routes import SessionService, session_router
from backend.setup_score import setup_router
from backend.portfolio_tools import portfolio_router
from backend.watchlists import watchlist_router
from backend.trend_alignment import trend_router
from backend.workstation_market import workstation_market_router
from backend.trade_plan import trade_plan_router
from backend.rotation import cancel_pending as cancel_rotations, rotation_router
from backend.exchange_archive import archive_router
from backend.discovery_policy import discovery_router
from backend.investor_routes import investor_router
from backend.buddy import Buddy, buddy_router
from backend.forecast_routes import forecast_router
from backend.decision_routes import decision_router
from backend.tracking_routes import tracking_router
from backend.news_routes import news_router
from backend.buddy_analysis import buddy_analysis_router
from backend import shortlist_recovery
from backend.shortlist_pipeline import ShortlistPipeline
from backend.shortlist_routes import shortlist_router
from backend.trading_mode import trading_mode_router
from backend.real_risk import real_risk_router
from backend.real_broker import real_orders_router
from backend.daily_loss import use_market
from backend.fast_path import FastPathEngine
from backend.hybrid_v3 import OutcomeAttributionLedger, revalidate_manual_proposal
from backend.nse_mcp import NseMcpClient, NseMcpError
from backend.dq_gate import DQGate
from backend.hop_timing import EventLoopLagMonitor, HopTimer
from backend.recorder import MarketRecorder, available_codecs
from backend.continuous_scheduler import PriorityReviewQueue, SchedulerSettings, load_scheduler_settings, save_scheduler_settings
from backend.budget_pacing import SessionPacer
from backend.rate_limit_buckets import RateLimitBucketStore
from backend.review_dedupe import ReviewDedupeGate
from backend.pre_ai_checks import PreAICheckTracker
from backend.graceful_lifecycle import DrainController, StartupStateMachine, handle_open_session_on_startup
from backend.logging_setup import configure_logging


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


_RECORDER_ENABLED = _env_flag("NEXUS_RECORDER", False)
_DQ_GATE_ENABLED = _env_flag("NEXUS_DQ_GATE", False)
_HOP_TIMING_ENABLED = _env_flag("NEXUS_HOP_TIMING", False)

log = logging.getLogger(__name__)
store = Store()
market = UpstoxMarket()
fast_path = FastPathEngine()
nse_mcp = NseMcpClient()
outcome_ledger = OutcomeAttributionLedger()
hop_timer = HopTimer(sample_kind="LIVE", forward_perf_log=False) if _HOP_TIMING_ENABLED else None
dq_gate = DQGate() if _DQ_GATE_ENABLED else None
recorder = (
    MarketRecorder(
        os.environ.get("NEXUS_RECORDER_DIR") or (Path(store.path).parent / "market"),
        format_name=os.environ.get("NEXUS_RECORDER_FORMAT", "auto"),
        queue_size=int(os.environ.get("NEXUS_RECORDER_QUEUE_SIZE", "16384")),
        min_free_mb=int(os.environ.get("NEXUS_RECORDER_MIN_FREE_MB", "512")),
        dq_gate=dq_gate,
        hop_timer=hop_timer,
    )
    if _RECORDER_ENABLED
    else None
)
fast_path.attach(market)
try:
    fast_path.sync_protected_positions(store)
except Exception as exc:  # noqa: BLE001
    log.warning("startup sync_protected_positions failed: %s", exc)
use_market(market)  # daily loss marks every held symbol from fresh LIVE quotes
providers = Providers()
ai_router = AIRouter(providers)
discovery = MarketDiscovery(market)
engine = Engine(market, providers, ai_router, discovery)
engine.fast_path = fast_path
drain_controller = DrainController()
startup_machine = StartupStateMachine(cooloff_s=0 if os.environ.get("NEXUS_MARKET_MODE") == "fixture" else 180)
priority_queue = PriorityReviewQueue(store)
session_pacer = SessionPacer(store, held_reserve_pct=0, afternoon_reserve_pct=0)
rate_buckets = RateLimitBucketStore(store)
dedupe_gate = ReviewDedupeGate()
pre_ai_checker = PreAICheckTracker()
engine.drain_controller = drain_controller
engine.startup_machine = startup_machine
engine.priority_queue = priority_queue
engine.pacer = session_pacer
engine.rate_buckets = rate_buckets
engine.dedupe_gate = dedupe_gate
engine.pre_ai_checker = pre_ai_checker
if os.environ.get("NEXUS_MARKET_MODE") == "fixture":
    startup_machine.advance(reconcile_ok=True, feeds_ok=True)
fast_path.on_protection_trigger(lambda _sym, _alerts: engine.wake_protection())
intelligence = IntelligenceWorker(market)
sessions = SessionService(market, providers, ai_router)
sessions.engine = engine
research = ResearchService(market, engine)
def shortlist_market_settings(store):
    # Fixture mode never reads the saved Upstox settings, so a saved token cannot reach live REST (I2).
    return MarketSettings() if fixture_mode() else load_settings(store)


shortlist = ShortlistPipeline(market, research, market_settings=shortlist_market_settings)


def fixture_mode():
    return os.environ.get("NEXUS_MARKET_MODE") == "fixture"

def shortlist_worker_allowed():
    # Real mode only; fixture mode (tests, e2e) needs the explicit flag so nothing fetches by accident.
    return not fixture_mode() or os.environ.get("NEXUS_SHORTLIST_FIXTURES") == "1"


class OrderRequest(BaseModel):
    symbol: str
    side: str
    quantity: int = Field(gt=0, le=10000)
    price: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    request_id: UUID | None = None
    plan_id: UUID | None = None
    emergency_exit_confirmed: bool = False  # user chose "Sell" in the Emergency Stop Sell/Hold dialog

class StopRequest(BaseModel):
    active: bool

worker = {"last_scan": None, "last_error": None}
started = monotonic()


def scan_once():
    settings = preferences(store)
    if not settings.auto_scan:
        return
    if not fixture_mode():
        return
    candidates = [row for row in scanner_rows() if row["momentum_score"] >= settings.minimum_score]
    for row in candidates[:settings.shortlist]:
        consensus(row["symbol"], store)
    worker.update(last_scan=utcnow(), last_error=None)


async def scan_worker(shutdown: asyncio.Event):
    elapsed = float("-inf")
    while not shutdown.is_set():
        try:
            settings = await run_in_threadpool(preferences, store)
            if settings.auto_scan and monotonic() - elapsed >= settings.scan_seconds:
                elapsed = monotonic()
                await run_in_threadpool(scan_once)
            elif not settings.auto_scan:
                elapsed = float("-inf")
        except Exception as error:
            worker["last_error"] = type(error).__name__
            elapsed = monotonic()
        try:
            await asyncio.wait_for(shutdown.wait(), timeout=2)
        except TimeoutError:
            pass


async def _supervise_worker(name: str, coro, health_map: dict):
    """Track structured lifecycle state for a lifespan worker without swallowing errors."""
    entry = health_map.setdefault(name, {
        "state": "RUNNING",
        "started_at": utcnow(),
        "stopped_at": None,
        "error_count": 0,
        "last_error": None,
    })
    entry["state"] = "RUNNING"
    entry["started_at"] = utcnow()
    entry["stopped_at"] = None
    try:
        result = await coro
    except asyncio.CancelledError:
        entry["state"] = "STOPPED"
        entry["stopped_at"] = utcnow()
        raise
    except Exception as exc:
        entry["state"] = "FAILED"
        entry["stopped_at"] = utcnow()
        entry["error_count"] = int(entry.get("error_count", 0)) + 1
        entry["last_error"] = f"{type(exc).__name__}: {exc}"[:240]
        logging.getLogger("nexus.workers").exception("Lifespan worker %s failed (%s)", name, type(exc).__name__)
        raise
    entry["state"] = "STOPPED"
    entry["stopped_at"] = utcnow()
    return result


async def supervise(name, worker, shutdown):
    """Keep essential workers recoverable and record failures without logging request data."""
    from backend.lifecycle import checkpoint

    failures = 0
    while not shutdown.is_set():
        started = monotonic()
        try:
            try:
                # Record healthy start so stale prior DEGRADED rows clear on clean boot/recovery.
                await run_in_threadpool(checkpoint, store, f"watchdog:{name}", "HEALTHY",
                                        {"failures": 0, "recovered": failures > 0})
            except Exception:
                pass
            await worker(store, shutdown)
            if shutdown.is_set():
                return
            raise RuntimeError("Worker returned before shutdown")
        except Exception as error:
            failures = 1 if monotonic() - started >= 60 else failures + 1
            frames = [f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}" for frame in extract_tb(error.__traceback__)]
            logging.getLogger("nexus.workers").error("%s failed (%s) at %s", name, type(error).__name__, " → ".join(frames))
            try:
                await run_in_threadpool(checkpoint, store, f"watchdog:{name}", "DEGRADED",
                                        {"failures": failures, "error": type(error).__name__, "frames": frames})
            except Exception:
                logging.getLogger("nexus.workers").error("%s could not persist its watchdog checkpoint", name)
            try:
                await asyncio.wait_for(shutdown.wait(), timeout=min(8, .25 * 2 ** min(failures, 5)))
            except TimeoutError:
                pass


def nse_mcp_catalog() -> dict[str, str]:
    try:
        with store.connect() as conn:
            return {
                str(sym).strip().upper(): str(key)
                for key, sym in conn.execute(
                    "SELECT instrument_key, symbol FROM discovery_catalog WHERE exchange='NSE' AND active=1"
                )
                if sym
            }
    except Exception:
        return {}


async def nse_mcp_keepalive(_database, shutdown: asyncio.Event) -> None:
    """Keep NSE MCP delayed snapshots warm whenever Upstox WebSocket is not CONNECTED."""
    try:
        await asyncio.wait_for(shutdown.wait(), timeout=5)
        return
    except TimeoutError:
        pass
    while not shutdown.is_set():
        try:
            if market.connection != "CONNECTED":
                cat = await run_in_threadpool(nse_mcp_catalog)
                await run_in_threadpool(nse_mcp.ingest_into_fast_path, fast_path, limit=500, catalog=cat)
        except Exception:
            pass
        try:
            await asyncio.wait_for(shutdown.wait(), timeout=300)
        except TimeoutError:
            pass


def _optimize_store(db) -> None:
    try:
        with db.connect() as conn:
            conn.execute("PRAGMA optimize")
    except Exception as exc:  # noqa: BLE001
        log.warning("shutdown PRAGMA optimize failed: %s", exc)


def _install_benign_win10054_filter(loop: asyncio.AbstractEventLoop | None = None) -> None:
    """Suppress only benign Windows Proactor WinError 10054 client-close noise; forward everything else."""
    import sys

    if sys.platform != "win32":
        return
    target_loop = loop or asyncio.get_running_loop()
    prev_handler = target_loop.get_exception_handler()

    def _handler(lp: asyncio.AbstractEventLoop, context: dict) -> None:
        exc = context.get("exception")
        msg = str(context.get("message") or "")
        if (
            isinstance(exc, ConnectionResetError)
            and getattr(exc, "winerror", None) == 10054
            and "_call_connection_lost" in msg
        ):
            logging.getLogger(__name__).debug("Ignoring benign Windows WebSocket/pipe disconnect (WinError 10054): %s", exc)
            return
        if prev_handler is not None:
            prev_handler(lp, context)
        else:
            lp.default_exception_handler(context)

    target_loop.set_exception_handler(_handler)


@asynccontextmanager
async def lifespan(_app):
    _install_benign_win10054_filter()
    shutdown = asyncio.Event()
    worker_health: dict[str, dict] = {}
    _app.state.worker_health = worker_health
    configure_logging(Path(store.path).parent / "app-logs")
    with DatabaseLock(store.path):
        perf_log.start(Path(store.path).parent / "perf-logs", perf_enabled())
        if recorder is not None:
            recorder.start()
            market.raw_tick_listeners.append(recorder.enqueue_raw)
        startup_info = await run_in_threadpool(handle_open_session_on_startup, store)
        await run_in_threadpool(recover, store, graceful_marker=startup_info.get("marker"))
        await run_in_threadpool(recover_research, store)
        await run_in_threadpool(buddy.recover, store)
        await run_in_threadpool(shortlist_recovery.recover, store)
        try:
            from backend.learning.distributed_learning import recover_distributed_learning_queue
            from backend.learning.scheduler import recover_orphaned_runs
            await run_in_threadpool(recover_orphaned_runs, store)
            await run_in_threadpool(recover_distributed_learning_queue, store)
        except Exception:
            logging.getLogger("nexus.workers").warning("Learning queue recovery skipped on startup")
        buddy.wake = asyncio.Event()
        if not fixture_mode():
            with store.connect() as conn:
                market.prioritize([row[0] for row in conn.execute("SELECT symbol FROM managed_positions")])
            await market.change_connection(await run_in_threadpool(load_settings, store))
        tasks = ([asyncio.create_task(_supervise_worker("scan_worker", scan_worker(shutdown), worker_health))] if fixture_mode() else
                 [asyncio.create_task(_supervise_worker("scanner", supervise("scanner", engine.scanner, shutdown), worker_health)),
                  asyncio.create_task(_supervise_worker("protection", supervise("protection", engine.protection_worker, shutdown), worker_health)),
                  asyncio.create_task(_supervise_worker("discovery", supervise("discovery", discovery.run, shutdown), worker_health)),
                  asyncio.create_task(_supervise_worker("desktop_worker", desktop_worker(store, shutdown), worker_health)),
                  asyncio.create_task(_supervise_worker("intelligence", intelligence.run(store, shutdown), worker_health)),
                  asyncio.create_task(_supervise_worker("intelligence_market", intelligence.run_market(store, shutdown), worker_health))])
        tasks.append(asyncio.create_task(_supervise_worker("sessions", sessions.worker(store, shutdown), worker_health)))
        tasks.append(asyncio.create_task(_supervise_worker("buddy", buddy.worker(store, shutdown), worker_health)))
        tasks.append(asyncio.create_task(_supervise_worker("activity", supervise("activity", lambda database, stop: activity_worker(database, market, stop), shutdown), worker_health)))
        if not fixture_mode():
            research.wake = asyncio.Event()
            tasks.append(asyncio.create_task(_supervise_worker("research", research.worker(store, shutdown), worker_health)))
            tasks.append(asyncio.create_task(_supervise_worker("research_reopen", research.reopen_worker(store, shutdown), worker_health)))
            tasks.append(asyncio.create_task(_supervise_worker("ipo_worker", ipo_worker(store, market, shutdown), worker_health)))
            tasks.append(asyncio.create_task(_supervise_worker("nse_mcp_keepalive", supervise("nse_mcp_keepalive", nse_mcp_keepalive, shutdown), worker_health)))
        if shortlist_worker_allowed():
            tasks.append(asyncio.create_task(_supervise_worker("shortlist", supervise("shortlist", shortlist.worker, shutdown), worker_health)))
        if hop_timer is not None:
            tasks.append(asyncio.create_task(_supervise_worker("event_loop_lag", EventLoopLagMonitor(hop_timer).run(shutdown), worker_health)))
        try:
            yield
        finally:
            shutdown.set()
            if recorder is not None and recorder.enqueue_raw in market.raw_tick_listeners:
                market.raw_tick_listeners.remove(recorder.enqueue_raw)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if recorder is not None:
                recorder.stop()
            perf_log.stop()
            await run_in_threadpool(_optimize_store, store)
            await run_in_threadpool(store.checkpoint_audit)  # S7: clean shutdown pins the chain head off-DB
            if not fixture_mode():
                config = await run_in_threadpool(load_settings, store)
                await market.change_connection(config.model_copy(update={"enabled": False}))


def perf_enabled():
    try:
        return store.setting("perf_logging") != "false"  # default ON
    except Exception:
        return True


class PerfTiming:
    """Pure ASGI: times each http request by route template (never the raw path or query) and status."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        status, t0 = [500], monotonic()

        async def seen(message):
            if message["type"] == "http.response.start":
                status[0] = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, seen)
        finally:
            route = getattr(scope.get("route"), "path", None) or "unmatched"
            if not route.startswith("/api/perf"):
                perf_log.record("http", route, (monotonic() - t0) * 1000, method=scope["method"], status=status[0], ok=status[0] < 500)


LOCAL_HOST = re.compile(r"(localhost|127\.0\.0\.1|\[::1\])(:\d{1,5})?")
DEV_DOCS = os.environ.get("NEXUS_DEV_DOCS") == "1"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
FRAME_HEADERS = [(b"x-frame-options", b"DENY"), (b"content-security-policy", b"frame-ancestors 'none'")]


def local_host(host):
    return bool(host) and LOCAL_HOST.fullmatch(host.lower()) is not None


class LocalGuard:
    """Pure ASGI: DNS-rebinding defence (Host) + cross-origin defence (Origin) for http and websocket, and anti-framing headers."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        headers = {key.decode("latin-1").lower(): value.decode("latin-1") for key, value in scope["headers"]}
        host, origin = headers.get("host", ""), headers.get("origin")
        names = [key.lower() for key, _ in scope["headers"]]
        duplicated = names.count(b"host") > 1 or names.count(b"origin") > 1  # handlers read the first value; refuse the ambiguity
        unsafe = scope["type"] == "websocket" or scope["method"] not in SAFE_METHODS
        if duplicated or not local_host(host) or (unsafe and origin is not None and origin.lower() not in {f"http://{host.lower()}", f"https://{host.lower()}"}):
            if scope["type"] == "websocket":
                await receive()
                return await send({"type": "websocket.close", "code": 1008})
            body = b'{"detail":"Open Nexus on the local address"}'
            await send({"type": "http.response.start", "status": 403, "headers": [
                (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()), *FRAME_HEADERS]})
            return await send({"type": "http.response.body", "body": body})

        async def framed(message):
            if message["type"] == "http.response.start":
                message = {**message, "headers": [*message.get("headers", []), *FRAME_HEADERS]}
            await send(message)

        await self.app(scope, receive, framed)


app = FastAPI(title="NEXUS PRO", version="2.2.0", description="Paper-trading only", lifespan=lifespan,
              docs_url="/docs" if DEV_DOCS else None, redoc_url="/redoc" if DEV_DOCS else None,
              openapi_url="/openapi.json" if DEV_DOCS else None)
app.state.worker_health = {}
app.add_middleware(LocalGuard)
app.add_middleware(PerfTiming)
buddy = Buddy(market, research)
def _on_upstox_reconnected():
    discovery.next_batch = 0
    shortlist.wake("upstox_reconnected", force=True)


app.include_router(upstox_router(market, lambda: store, on_reconnected=_on_upstox_reconnected))
app.include_router(algo_data_router(lambda: store))
app.include_router(engine_router(engine, providers, lambda: store, ai_router))
app.include_router(intelligence_router(intelligence, lambda: store))
app.include_router(session_router(sessions, lambda: store, fixture_mode))
app.include_router(activity_router(lambda: store, engine, market, research))
app.include_router(strategy_router(lambda: store, market))
def _on_exchange_change(_ex):
    discovery.next_catalog = 0
    discovery.next_batch = 0
    market.subscription_updates.set()
    try:
        shortlist.wake("exchange_focus_changed", force=True)
    except Exception:
        pass


app.include_router(research_router(research, lambda: store, on_exchange_change=_on_exchange_change))
app.include_router(archive_router(lambda: store, on_imported=lambda _res: shortlist.wake("archive_imported", force=True)))
app.include_router(discovery_router(lambda: store, market))
app.include_router(buddy_router(buddy, lambda: store))
app.include_router(investment_router(market, lambda: store))
app.include_router(board_router(market, lambda: store))
app.include_router(holdings_router(market, lambda: store))
app.include_router(setup_router(market, lambda: store))
app.include_router(portfolio_router(lambda: store, market, fixture_mode))
app.include_router(watchlist_router(lambda: store, market))
app.include_router(workstation_market_router(lambda: store, market, fixture_mode))
app.include_router(trade_plan_router(lambda: store, market))
from backend.broker_config import broker_config_router
app.include_router(broker_config_router(lambda: store))
app.include_router(rotation_router(lambda: store, market, fixture_mode))
app.include_router(trend_router(lambda: store, market))
app.include_router(investor_router(market, lambda: store, fixture_mode))
app.include_router(forecast_router(lambda: store, market, fixture_mode))
app.include_router(decision_router(lambda: store))
from backend.paper_execution import paper_orders_router
app.include_router(paper_orders_router(lambda: store, market, fixture_mode))
from backend.order_flow_service import OrderFlowService
from backend.order_flow_routes import order_flow_router
order_flow_service = OrderFlowService(lambda: store, market, fixture_mode)
engine.order_flow = order_flow_service
app.include_router(order_flow_router(order_flow_service))


@app.get("/favicon.ico", include_in_schema=False)
def favicon(request: Request):
    localhost_settings(request)
    return Response(status_code=204)
app.include_router(guardian_router(lambda: store, market))
app.include_router(tracking_router(lambda: store))
app.include_router(trading_mode_router(lambda: store))
app.include_router(real_risk_router(lambda: store))
app.include_router(real_orders_router(lambda: store))
app.include_router(news_router(lambda: store))
app.include_router(shortlist_router(shortlist, lambda: store, market, research))
app.include_router(buddy_analysis_router(lambda: store, market, providers, fixture_mode, ai_router=ai_router))
from backend.buddy_chat_v2 import buddy_chat_v2_router
app.include_router(buddy_chat_v2_router(lambda: store, market, providers, fixture_mode, ai_router=ai_router))
from backend.demo_routes import demo_router
app.include_router(demo_router)
from backend.strategy_book import strategy_router
app.include_router(strategy_router(lambda: store, localhost_settings))
from backend.main_brain_allocator import main_brain_router
app.include_router(main_brain_router(lambda: store, localhost_settings))
from backend.learning.routes import learning_router
app.include_router(learning_router(lambda: store, localhost_settings, sessions=sessions, rate_buckets=engine.rate_buckets, providers=providers, ai_router=ai_router))
from backend.monitoring_routes import monitoring_router
app.include_router(monitoring_router(lambda: store, localhost_settings, app_state=app.state))


@app.exception_handler(MarketError)
async def market_error(_request: Request, error: MarketError):
    retry = {"Retry-After": str(max(1, error.retry_after))} if error.status == 429 and error.retry_after is not None else {}
    return JSONResponse({"detail": str(error)}, status_code=error.status, headers=retry)


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, error: RequestValidationError):
    if request.url.path.startswith("/api/ai-router"):
        details = [item["msg"] for item in error.errors() if item["type"] != "extra_forbidden"]
        return JSONResponse({"detail": " · ".join(details[:6]) or "Invalid router settings"}, status_code=422)
    if request.url.path.startswith("/api/intelligence/"):
        return JSONResponse({"detail": "Invalid corporate intelligence request"}, status_code=422)
    if request.url.path.startswith("/api/holdings"):
        return JSONResponse({"detail": "Invalid holdings request"}, status_code=422)
    return await request_validation_exception_handler(request, error)


static = Path(__file__).parent / "static"


class WorkstationAssets(StaticFiles):
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


app.mount("/assets", WorkstationAssets(directory=static), name="assets")

@app.get("/")
def dashboard():
    return FileResponse(static / "index.html", headers={"Cache-Control": "no-cache"})

@app.get("/vendor/lightweight-charts.js", include_in_schema=False)
def chart_library():
    file = static.parents[1] / "node_modules" / "lightweight-charts" / "dist" / "lightweight-charts.standalone.production.js"
    if not file.is_file():
        raise HTTPException(503, "Install the chart dependency with npm ci.")
    return FileResponse(file, media_type="text/javascript")

@app.get("/api/health")
def health(): return {"status": "ok", "mode": "PAPER", "live_execution_enabled": False}

@app.get("/api/fast-path")
def fast_path_status(request: Request):
    localhost_settings(request)
    return {"last_frame_ns": market.last_frame_ns, **fast_path.snapshot()}


@app.get("/api/fast-path/screen")
def fast_path_screen(request: Request, limit: int = Query(25, ge=1, le=200),
                     exchange: Literal["BOTH", "NSE", "BSE"] | None = Query(None)):
    from backend.discovery_policy import active_exchange
    localhost_settings(request)
    if exchange is None:
        with store.connect() as conn:
            exchange = active_exchange(conn)
    return fast_path.screen_universe(limit=limit, exchange=exchange)


@app.get("/api/nse-mcp/status")
def nse_mcp_status(request: Request):
    localhost_settings(request)
    return nse_mcp.status()


@app.get("/api/nse-mcp/indices")
def nse_mcp_indices(request: Request, name_filter: str = "", group: str = ""):
    localhost_settings(request)
    try:
        return nse_mcp.live_indices(name_filter=name_filter, group=group)
    except NseMcpError as exc:
        raise HTTPException(exc.status, str(exc)) from None


@app.get("/api/nse-mcp/quote/{symbol}")
def nse_mcp_quote(symbol: str, request: Request):
    localhost_settings(request)
    try:
        return nse_mcp.stock_quote(symbol)
    except NseMcpError as exc:
        raise HTTPException(exc.status, str(exc)) from None


@app.get("/api/nse-mcp/history/{symbol}")
def nse_mcp_history(symbol: str, request: Request, months: int = Query(6, ge=1, le=60)):
    localhost_settings(request)
    try:
        return nse_mcp.stock_history(symbol, months=months)
    except NseMcpError as exc:
        raise HTTPException(exc.status, str(exc)) from None


@app.get("/api/nse-mcp/research/{symbol}")
def nse_mcp_research(symbol: str, request: Request, months: int = Query(6, ge=1, le=60)):
    localhost_settings(request)
    return nse_mcp.fast_research_bundle(symbol, months=months)


@app.post("/api/nse-mcp/sync-fast-path")
def nse_mcp_sync_fast_path(request: Request, limit: int = Query(500, ge=1, le=2500)):
    localhost_settings(request)
    try:
        return nse_mcp.ingest_into_fast_path(fast_path, limit=limit, catalog=nse_mcp_catalog())
    except NseMcpError as exc:
        raise HTTPException(exc.status, str(exc)) from None


@app.post("/api/nse-mcp/sync-bars")
def nse_mcp_sync_bars(request: Request, limit: int = Query(250, ge=1, le=500)):
    localhost_settings(request)
    try:
        result = nse_mcp.sync_eod_bars(store, limit=limit)
    except NseMcpError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    if result.get("updated_bars", 0) > 0:
        shortlist.wake("nse_mcp_eod_sync", force=True)
    return result


@app.get("/api/hybrid/status")
def hybrid_status(request: Request):
    localhost_settings(request)
    from backend.hybrid_v3 import AIExecutionMode, MAX_FULL_COMBINED, MAX_LTPC_COMBINED
    from backend.split_key_router import SplitKeyRoleRouter
    env_flag = os.environ.get("NEXUS_LLM_ENABLED")
    mode = AIExecutionMode.DETERMINISTIC.value if (env_flag or "").strip().lower() in {"0", "false", "no"} else AIExecutionMode.HYBRID.value
    split_status = SplitKeyRoleRouter().status(store, providers=providers)
    return {
        "ai_execution_mode": mode,
        "read_only_upstox": True,
        "real_orders_permitted": False,
        "combined_limits": {"ltpc": MAX_LTPC_COMBINED, "full": MAX_FULL_COMBINED},
        "fast_path": {"instruments": len(fast_path.states), "indicator_series": len(fast_path.indicators),
                      "protected_positions": len(fast_path.protection.positions)},
        "outcomes": outcome_ledger.summary(),
        "nse_mcp": nse_mcp.metrics_snapshot(),
        "paid_budget_locked": split_status["paid_budget_locked"],
        "shared_key_warning": split_status["shared_key_warning"],
        "split_key_routing": split_status,
    }

@app.get("/api/dashboard")
def dashboard_data():
    quotes, source = (None, "SIMULATED") if fixture_mode() else market.quote_snapshot()
    ticks = list((quotes or {}).items())
    changes = [row["change_pct"] for symbol, row in ticks if symbol not in INDEX_KEYS
               and row["source"] == "LIVE" and row["change_pct"] is not None]
    status = market.status(load_settings(store))
    pos_marks = None
    if not fixture_mode() and hasattr(market, "position_marks"):
        with store.connect() as conn:
            held_syms = [r[0] for r in conn.execute("SELECT symbol FROM positions WHERE quantity>0 ORDER BY symbol")]
        if held_syms:
            pos_marks = market.position_marks(held_syms)
    account = snapshot(store, quotes, position_marks=pos_marks)
    manual = None
    if not fixture_mode():
        row = active_session(store)
        manual = {"buy": False, "sell": False, "symbols": []}
        if row:
            try:
                config = guard_order_window(row, row["id"], None, int(time()))
            except ValueError:
                pass
            else:
                manual = {"buy": config.manual_buy, "sell": config.manual_sell, "symbols": config.symbols,
                          "cutoff": entry_cutoff(row), "session_id": row["id"]}
    with store.connect() as conn:
        start_cap_rupees = round(starting_capital_paise(conn) / 100, 2)
    return {**account, "quote_source": source, "buy_cap": PAPER_BUY_CAP, "fee_rate": FEE_RATE,
            "starting_capital": start_cap_rupees, "upstox_state": status["websocket"],
            "market_session": status["segments"].get("NSE_EQ") or status["segments"].get("BSE_EQ"),
            "breadth": {"advancing": sum(change > 0 for change in changes), "declining": sum(change < 0 for change in changes),
                        "unchanged": sum(change == 0 for change in changes), "coverage": len(changes)},
            "indices": {symbol: row for symbol, row in ticks if symbol in INDEX_KEYS}, "manual_orders": manual}


class PaperCapitalUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cash_rupees: float = Field(..., ge=100, le=10_000_000, allow_inf_nan=False)


@app.post("/api/paper/capital")
def update_paper_capital(request: Request, body: PaperCapitalUpdate):
    localhost_settings(request)
    try:
        return set_paper_capital(store, body.cash_rupees, actor="user")
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None

class ClientTiming(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=r"^[A-Za-z0-9#/_.:-]{1,60}$")
    ms: float = Field(ge=0, le=600000, allow_inf_nan=False)


class ClientTimings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    events: list[ClientTiming] = Field(max_length=50)


class PerfSettings(BaseModel):
    enabled: bool


@app.get("/api/perf/summary")
def perf_summary(request: Request, minutes: int = Query(15, ge=1, le=1440)):
    localhost_settings(request)
    return perf_log.summary(minutes)


@app.put("/api/perf/settings")
def perf_settings(request: Request, body: PerfSettings):
    localhost_settings(request)
    with store.connect() as conn:
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)",
                     ("perf_logging", "true" if body.enabled else "false"))
        store.audit("perf_settings_updated", {"enabled": body.enabled}, conn, actor="user")
    perf_log.set_enabled(body.enabled)
    return {"enabled": perf_log.enabled()}


@app.post("/api/perf/client")
async def perf_client(request: Request):
    localhost_settings(request)
    raw = await request.body()
    if len(raw) > 8192:
        raise HTTPException(413, "Timing batch too large")
    try:
        batch = ClientTimings.model_validate_json(raw)
    except ValidationError:
        raise HTTPException(422, "Invalid timing batch") from None
    for event in batch.events:
        perf_log.record("client", event.name, event.ms)
    return {"accepted": len(batch.events)}


@app.websocket("/api/stream")
async def dashboard_stream(socket: WebSocket, delta: bool = False):
    origin = socket.headers.get("origin")
    if socket.url.hostname not in {"localhost", "127.0.0.1", "::1"} or (
            origin and origin not in {f"http://{socket.headers.get('host')}", f"https://{socket.headers.get('host')}"}):
        await socket.close(code=1008)
        return
    await socket.accept()
    try:
        next_full = 0
        prior_market = None
        incremental = delta and not fixture_mode()
        while True:
            if monotonic() >= next_full:
                await socket.send_json(await run_in_threadpool(dashboard_data))
                next_full = monotonic() + 5
            elif incremental:
                quotes, _ = market.quote_snapshot(INDEX_KEYS)
                with market.lock:
                    market_session = market.segments.get("NSE_EQ") or market.segments.get("BSE_EQ")
                update = {"kind": "market_ribbon", "market_session": market_session,
                          "indices": {symbol: {"price": row["price"], "source": row["source"]} for symbol, row in quotes.items()}}
                if update != prior_market:
                    await socket.send_json(update)
                    prior_market = update
            try:
                await asyncio.wait_for(socket.receive_text(), timeout=.5 if incremental else 5)
                next_full = 0
            except TimeoutError:
                continue
    except (WebSocketDisconnect, ConnectionResetError, BrokenPipeError):
        pass

@app.get("/api/scanner")
def scanner(exchange: Literal["BOTH", "NSE", "BSE"] = "BOTH"):
    rows = scanner_rows() if fixture_mode() else market.scanner()
    if exchange == "BOTH":
        return rows
    return [r for r in rows if (r.get("exchange") or ("BSE" if str(r.get("symbol", "")).startswith("BSE:") else "NSE")) == exchange]

@app.get("/api/candles/{symbol}")
def market_candles(symbol: str, interval: str = "5m", start: date | None = None, end: date | None = None, period: str = "1D"):
    if not fixture_mode() or start or end:
        source, resolution, bars = market.chart_data(store, load_settings(store), symbol, interval, start, end, period)
        return {"source": source, "interval": resolution, "candles": bars}
    if symbol not in INSTRUMENTS or interval not in INTERVALS:
        raise HTTPException(404, "Unknown instrument or interval")
    return {"source": "SIMULATED", "interval": interval, "candles": candles(symbol, interval)}

@app.get("/api/preferences")
def get_preferences():
    values = preferences(store)
    if fixture_mode() and not values.symbol:
        values = values.model_copy(update={"symbol": "INFY"})
    return {"version": 1, "values": values, "schema": Preferences.model_json_schema()}

@app.put("/api/preferences")
def put_preferences(value: Preferences, request: Request):
    localhost_settings(request)
    if value.symbol and not fixture_mode():
        market.symbol_key(load_settings(store), value.symbol)
    saved = save_preferences(store, value)
    store.audit("preferences_updated", {"symbol": value.symbol, "auto_scan": value.auto_scan}, actor="user")
    return saved

@app.get("/api/preferences/history")
def get_preference_history():
    return preference_history(store)

@app.get("/api/system/recorder")
def system_recorder_status(request: Request):
    localhost_settings(request)
    flags = {
        "NEXUS_RECORDER": _RECORDER_ENABLED,
        "NEXUS_DQ_GATE": _DQ_GATE_ENABLED,
        "NEXUS_HOP_TIMING": _HOP_TIMING_ENABLED,
    }
    if recorder is not None:
        return {"flags": flags, **recorder.metrics()}
    return {
        "flags": flags,
        "running": False,
        "codec": None,
        "available_codecs": available_codecs(),
        "queue_depth": 0,
        "queue_capacity": 0,
        "peak_queue_depth": 0,
        "enqueued": 0,
        "written": 0,
        "dropped_queue_full": 0,
        "drop_rate": 0.0,
        "write_errors": 0,
        "partitions_written": 0,
        "low_disk_stopped": False,
        "integrity_errors": [],
        "dq_gate": dq_gate.stats() if dq_gate is not None else None,
        "hop_timing": hop_timer.snapshot() if hop_timer is not None else None,
    }


@app.get("/api/system")
def system_status():
    if fixture_mode():
        scanner = {"scanner_enabled": preferences(store).auto_scan, **worker}
    else:
        status = engine.status(store)
        scanner = {"scanner_enabled": status["state"] == "RUNNING", "last_scan": status["last_scan"],
                   "last_error": status["error"], "session_scanner": status["state"]}
    with store.connect() as conn:
        cache = dict(conn.execute("SELECT result,total FROM research_cache_usage"))
    return {**disk_status(store), "uptime_seconds": int(monotonic() - started), **scanner,
            "evidence_cache_hits": cache.get("hit", 0), "evidence_cache_misses": cache.get("miss", 0),
            "review_cache_hits": cache.get("review_hit", 0)}

@app.post("/api/backtests")
def backtest(body: BacktestRequest, request: Request):
    localhost_settings(request)
    req_obj = body
    try:
        if "brokerage_plan" not in req_obj.model_fields_set:
            with store.connect() as conn:
                req_obj = req_obj.model_copy(update={"brokerage_plan": brokerage_for(conn)})
        if req_obj.start or req_obj.end:
            if not req_obj.start or not req_obj.end or req_obj.bars:
                raise ValueError("Provide both Upstox historical dates or a CSV")
            if "symbol" not in req_obj.model_fields_set:
                raise ValueError("Select the instrument to request from Upstox")
            bars = market.candles(load_settings(store).model_copy(update={"enabled": True}), req_obj.symbol,
                                  req_obj.interval, req_obj.start, req_obj.end)
            validated = BacktestRequest.model_validate({**req_obj.model_dump(exclude={"bars"}), "bars": [
                {key: value for key, value in item.items() if key != "volume"} for item in bars
            ]})
            return {**run_backtest(validated), "source": "UPSTOX HISTORICAL"}
        if not req_obj.bars and not fixture_mode():
            raise ValueError("Enter Upstox historical dates or upload an OHLC CSV")
        return run_backtest(req_obj)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error

@app.get("/api/decisions")
def decision_history():
    return store.decisions()

@app.get("/api/activity")
def activity():
    return store.activity()

@app.post("/api/decisions/{symbol}")
async def create_decision(symbol: str, request: Request):
    if not fixture_mode():
        localhost_settings(request)
        try:
            identifier = await run_in_threadpool(begin_research, store, ResearchSettings(mode="individual", symbols=[symbol], minutes=15))
        except ValueError as error:
            raise HTTPException(409, str(error)) from None
        research.wake.set()
        return {"research_id": identifier}
    if symbol not in INSTRUMENTS: raise HTTPException(404, "Unknown instrument")
    return consensus(symbol, store)

def confirmed_order_quote(order: OrderRequest, request: Request):
    symbol = order.symbol.strip().upper()
    instrument = None
    observed = None
    fixture = fixture_mode()
    if fixture:
        if symbol not in INSTRUMENTS:
            raise HTTPException(422, "Instrument is not eligible")
        price = INSTRUMENTS[symbol]["price"]
    else:
        localhost_settings(request)
        quotes, _ = market.quote_snapshot()
        tick = quotes.get(symbol)
        if not tick or tick["source"] != "LIVE" or tick["segment"] not in {"NSE_EQ", "BSE_EQ"}:
            raise HTTPException(409, "A fresh Upstox cash equity quote during the normal session is required")
        price = tick["price"]
        observed = tick.get("trade_time")
        if order.side.upper() == "BUY":
            instrument = market.fee_instrument(symbol, tick)
    if order.price is not None and order.price != price:
        raise HTTPException(422, "Paper orders must use the current server quote")
    return symbol, price, instrument, observed


@app.post("/api/orders/estimate")
def estimate_order(order: OrderRequest, request: Request):
    symbol, price, instrument, _ = confirmed_order_quote(order, request)
    side = order.side.upper()
    if side not in {"BUY", "SELL"}:
        raise HTTPException(422, "Select BUY or SELL")
    gross = paise(price) * order.quantity
    with store.connect() as conn:
        terms = paper_order_terms(conn, symbol, instrument, managed=not fixture_mode(), session=active(conn))
        fees = paper_charges(conn, terms, day_key(), side, gross)
    return {"price": price, "fees_paise": fees.total, "breakdown_paise": asdict(fees),
            "net_paise": gross + fees.total if side == "BUY" else gross - fees.total,
            "product": terms.product if terms else None}


@app.get("/api/paper-costs")
def paper_cost_config(request: Request):
    localhost_settings(request)
    with store.connect() as conn:
        return brokerage_for(conn)


@app.put("/api/paper-costs")
def save_paper_cost_config(plan: BrokeragePlan, request: Request):
    localhost_settings(request)
    with store.connect() as conn:
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('paper_brokerage',?)", (plan.model_dump_json(),))
        store.audit("paper_brokerage_updated", plan.model_dump(mode="json"), conn)
    return plan


@app.post("/api/orders")
def paper_order(order: OrderRequest, request: Request):
    if order.request_id is None and not fixture_mode():
        raise HTTPException(422, "request_id is required so a retry cannot double-fill")
    symbol, price, instrument, observed = confirmed_order_quote(order, request)
    request_id = str(order.request_id) if order.request_id else None
    try:
        if not fixture_mode() and order.side.upper() == "BUY" and not order.emergency_exit_confirmed:
            from backend.paper_execution import pending_reserved_paise
            from backend.rotation import cash_reserved

            with store.connect() as conn:
                rows = dict(conn.execute("SELECT key,value FROM settings WHERE key IN ('emergency_stop','cash')").fetchall())
                reserved_p = cash_reserved(conn) + pending_reserved_paise(conn)
                now_s = float(conn.execute("SELECT unixepoch()").fetchone()[0])
                plan_expires = now_s + 30.0
                if order.plan_id:
                    pr = conn.execute("SELECT expires FROM paper_trade_plans WHERE id=?", (str(order.plan_id),)).fetchone()
                    if pr is not None:
                        plan_expires = float(pr[0])
            stop_on = rows.get("emergency_stop") == "true"
            available_cash = max(0.0, float(rows.get("cash") or 0.0) - reserved_p / 100.0)
            quote_age = max(0.0, now_s - float(observed)) if isinstance(observed, (int, float)) else 0.0
            ok_prop, prop_reasons = revalidate_manual_proposal(
                {"side": "BUY", "qty": order.quantity, "expires_at": plan_expires},
                live_price=float(price), quote_age_s=quote_age,
                available_cash=available_cash, emergency_stop=stop_on,
                now=now_s,
            )
            if not ok_prop:
                raise HTTPException(422, "; ".join(prop_reasons))
        prior_pos = None
        if order.side.upper() == "SELL":
            prior_pos = next((p for p in store.positions() if p["symbol"] == symbol and p["quantity"] > 0), None)
        res = execute(store, symbol, order.side.upper(), order.quantity, price, request_id,
                      require_manual_authorization=not fixture_mode(), instrument=instrument,
                      issuer=instrument.isin if instrument else None, quote_observed_at=observed,
                      trade_plan_id=str(order.plan_id) if order.plan_id else None, require_trade_plan=not fixture_mode(),
                      emergency_exit=order.emergency_exit_confirmed)
        if prior_pos is not None:
            try:
                now_ts = time()
                outcome_ledger.record(
                    symbol=symbol, strategy="SWING",
                    entry_ts=now_ts - 1.0, exit_ts=now_ts,
                    entry_price=float(prior_pos["average_price"]), exit_price=float(price),
                    qty=int(order.quantity), cost_rupees=float(res.get("fee") or 0.0) if isinstance(res, dict) else 0.0,
                )
            except Exception as exc:  # noqa: BLE001
                log.warning("outcome_ledger.record failed for %s: %s", symbol, exc)
        try:
            fast_path.sync_protected_positions(store)
        except Exception as exc:  # noqa: BLE001
            log.warning("sync_protected_positions failed after order for %s: %s", symbol, exc)
        return res
    except EmergencyStopConfirmRequired as exc: raise HTTPException(409, exc.detail)
    except ValueError as exc: raise HTTPException(422, str(exc))

def evidence_pause_state():
    with store.connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key='evidence_pause'").fetchone()
    return {"paused": row is not None, "since": int(row[0]) if row else None,
            "reason": "Evidence collection failed repeatedly; new research and entries are paused. Protection continues."
            if row else None}


@app.get("/api/engine/evidence-pause")
def evidence_pause(request: Request):
    localhost_settings(request)
    return evidence_pause_state()


@app.post("/api/engine/evidence-resume")
def evidence_resume(request: Request):
    localhost_settings(request)
    store.audit("evidence_resume_requested", {"was_paused": evidence_pause_state()["paused"]}, actor="user")
    engine.resume_evidence(store)
    return evidence_pause_state()


@app.post("/api/emergency-stop")
def emergency_stop(body: StopRequest):
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE settings SET value=? WHERE key='emergency_stop'", ("true" if body.active else "false",))
        if body.active:
            now = conn.execute("SELECT unixepoch()").fetchone()[0]
            cancel_rotations(store, conn, now, "Emergency stop activated")
        store.audit("emergency_stop", {"active": body.active}, conn, actor="user")
    return {"emergency_stop": body.active}


@app.post("/api/system/drain")
async def system_drain(request: Request, deadline_s: int = Query(90, ge=0, le=300), expected_return_s: int = Query(120, ge=10, le=3600)):
    localhost_settings(request)
    drain_controller.deadline_s = deadline_s
    drain_controller.begin_drain(store, expected_return_s=expected_return_s)
    # Wait up to deadline_s for in-flight reviews to finish cleanly before checkpointing remainder
    in_flight = [j for j in list(engine.review_jobs) if not j.done()]
    if in_flight and deadline_s > 0:
        await asyncio.wait(in_flight, timeout=deadline_s)
    result = drain_controller.finish_drain(
        store,
        queue=priority_queue,
        pacer=session_pacer,
        buckets=rate_buckets,
        expected_return_s=expected_return_s,
    )
    return result


@app.get("/api/system/lifecycle")
def system_lifecycle(request: Request):
    localhost_settings(request)
    policy = active_session(store)
    ai_cap = 0
    if policy is not None:
        try:
            ai_cap = settings_of(policy).ai_calls
        except Exception:
            ai_cap = 0
    pacing_enabled = engine_config(store).budget_pacing_enabled
    with store.connect() as conn:
        from backend.learning.distributed_learning import distributed_learning_metrics
        from backend.learning.provider_discovery import discover_free_learning_providers

        free_disc = discover_free_learning_providers(conn, rate_buckets=rate_buckets)
        dist_m = distributed_learning_metrics(conn, rate_buckets=rate_buckets)
        free_providers = {
            "eligible_count": free_disc["summary"]["eligible"],
            "rejected_count": free_disc["summary"]["rejected"],
            "total_daily_cap": free_disc["summary"]["total_daily_cap"],
            "total_used_today": free_disc["summary"]["total_used_today"],
            "total_failed_today": free_disc["summary"]["total_failed_today"],
            "total_remaining_quota": free_disc["summary"]["total_remaining_quota"],
            "all_exhausted": free_disc["summary"]["all_exhausted"],
            "deferral_reason": free_disc["summary"]["deferral_reason"],
            "queued_learning_jobs": int((dist_m.get("queue_depth_by_state") or {}).get("QUEUED_NEXT_WINDOW", 0))
            + int((dist_m.get("queue_depth_by_state") or {}).get("PENDING", 0)),
            "queued_review_jobs": int(priority_queue.stats().get("queued", 0)),
            "providers": free_disc["eligible"],
            "rejected": free_disc["rejected"],
        }
    reserves_active = (session_pacer.held_reserve_pct > 0 or session_pacer.afternoon_reserve_pct > 0)
    if not pacing_enabled or not reserves_active:
        pacing = {
            "allowed": True,
            "state": "OK" if free_providers["total_remaining_quota"] > 0 or ai_cap > 0 else "DISABLED",
            "reason": None if free_providers["total_remaining_quota"] > 0 else (free_providers["deferral_reason"] or "Budget pacing disabled"),
            "window": None,
            "total_budget_calls": free_providers["total_daily_cap"] if free_providers["total_daily_cap"] > 0 else ai_cap,
            "session_ai_calls_cap": ai_cap,
            "used_calls": free_providers["total_used_today"],
            "remaining_calls": free_providers["total_remaining_quota"] if free_providers["total_daily_cap"] > 0 else ai_cap,
            "held_reserve_calls": 0,
            "afternoon_reserve_calls": 0,
            "window_allowance": free_providers["total_remaining_quota"] if free_providers["total_daily_cap"] > 0 else ai_cap,
            "next_window_at": None,
        }
    elif ai_cap <= 0:
        pacing = {
            "allowed": True,
            "state": "MONITOR",
            "reason": "Monitor-only or idle session (0 AI calls configured)",
            "window": None,
            "total_budget_calls": 0,
            "used_calls": 0,
            "remaining_calls": 0,
            "held_reserve_calls": 0,
            "afternoon_reserve_calls": 0,
            "window_allowance": 0,
            "next_window_at": None,
        }
    else:
        with store.connect() as conn:
            sess_calls = conn.execute(
                "SELECT COUNT(*) FROM ai_requests WHERE session_id=?",
                (policy["id"],),
            ).fetchone()[0] if policy is not None else 0
        pacing = session_pacer.snapshot(ai_cap, used_calls_override=sess_calls)
    return {
        "drain": drain_controller.status(),
        "startup": startup_machine.status(),
        "queue": priority_queue.stats(),
        "pacing": pacing,
        "free_providers": free_providers,
        "rate_limits": rate_buckets.all_snapshots(),
        "dedupe": dedupe_gate.stats(),
        "pre_ai": pre_ai_checker.stats(),
        "emergency_stop": store.setting("emergency_stop") == "true",
    }


@app.get("/api/scheduler/settings")
def get_scheduler_settings(request: Request):
    localhost_settings(request)
    return load_scheduler_settings(store).model_dump()


@app.put("/api/scheduler/settings")
def put_scheduler_settings(body: SchedulerSettings, request: Request):
    localhost_settings(request)
    saved = save_scheduler_settings(store, body, actor="user")
    priority_queue.reload_settings()
    session_pacer.held_reserve_pct = saved.held_reserve_pct
    session_pacer.afternoon_reserve_pct = saved.afternoon_reserve_pct
    engine.max_concurrent_reviews = saved.max_concurrent_reviews
    engine._review_sem = asyncio.Semaphore(saved.max_concurrent_reviews)
    return saved.model_dump()
