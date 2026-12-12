import asyncio
from datetime import datetime, timedelta, timezone
import json
from threading import Event
from time import time
from uuid import uuid4

import pytest

from backend.ai_providers import ProviderConfig, ProviderError, Providers
from backend.ai_router import AIRouter
from tests.gate_helpers import seed_pass
from backend.core import RiskEngine, Store, execute
from backend.discovery_policy import coverage, quote_state
from backend.engine import ROLES, Engine, EngineConfig, save_engine
from backend.lifecycle import (
    SessionSettings,
    active_session,
    authorize,
    claim,
    enqueue,
    entry_cutoff,
    liquidation_cutoff,
)
from backend.market_intelligence import (
    MarketDiscovery,
    quote_data,
    scan_view,
    validate_candidate,
)
from backend.upstox import MarketSettings, UpstoxMarket, effective_parallel_batches, resource_bounds


IST = timezone(timedelta(hours=5, minutes=30))


class _StubMarket(UpstoxMarket):
    def __init__(self):
        super().__init__()
        self.catalog = {
            "INFY": {"symbol": "INFY", "instrument_key": "NSE_EQ|INE009A01021", "autonomous_eligible": True, "isin": "INE009A01021"},
            "TCS": {"symbol": "TCS", "instrument_key": "NSE_EQ|INE467B01029", "autonomous_eligible": True, "isin": "INE467B01029"},
            "WIPRO": {"symbol": "WIPRO", "instrument_key": "NSE_EQ|INE075A01022", "autonomous_eligible": True, "isin": "INE075A01022"},
        }
        self.segments = {"NSE_EQ": "NORMAL_OPEN", "BSE_EQ": "NORMAL_OPEN"}
        self.ticks = {}

    def quote_snapshot(self):
        return dict(self.ticks), "UPSTOX"

    def instrument_catalog(self, settings, *, all_exchanges=True):
        return dict(self.catalog)


def _fresh_quote_payload(key, *, price=1500.0, prev=1470.0, volume=10000, trade_time=None, now=None):
    now = int(time()) if now is None else int(now)
    traded = now - 2 if trade_time is None else int(trade_time)
    return {
        "instrument_token": key,
        "last_price": price,
        "prev_close_price": prev,
        "volume": volume,
        "last_trade_time": traded * 1000,
        "timestamp": now * 1000,
        "lower_circuit_limit": price * 0.9,
        "upper_circuit_limit": price * 1.1,
        "depth": {
            "buy": [{"price": price - 0.5, "quantity": 100}],
            "sell": [{"price": price + 0.5, "quantity": 100}],
        },
    }


def test_task1_illiquid_freshly_fetched_quotes_never_count_as_fresh_or_executable(tmp_path):
    store = Store(tmp_path / "t1.sqlite")
    market = _StubMarket()
    now = int(time())
    authorize(store, SessionSettings(mode="paper", duration="60"), now + 3600, now=now)
    session = active_session(store)

    # Zero volume freshly fetched quote -> ILLIQUID_NO_RECENT_TRADE
    q_zero, reason_zero = quote_data(_fresh_quote_payload("NSE_EQ|INE009A01021", volume=0, now=now), now)
    assert q_zero is not None and reason_zero == "No traded volume"
    assert quote_state(now, q_zero["trade_time"], q_zero["volume"], now, reason_zero) == "ILLIQUID_NO_RECENT_TRADE"

    # Old trade_time (>60s) freshly fetched quote -> ILLIQUID_NO_RECENT_TRADE
    q_old, reason_old = quote_data(_fresh_quote_payload("NSE_EQ|INE467B01029", trade_time=now - 120, now=now), now)
    assert q_old is not None and reason_old == "Last trade older than 60 seconds"
    assert quote_state(now, q_old["trade_time"], q_old["volume"], now, reason_old) == "ILLIQUID_NO_RECENT_TRADE"

    with store.connect() as conn:
        from backend.discovery_policy import day_key, synchronize
        today = day_key(now)
        synchronize(conn, market.catalog, today)
        conn.execute("INSERT INTO discovery_checkpoints VALUES(?,2,'[]',NULL,?,?,3,'{}',0)", (today, now, now))
        conn.execute("INSERT INTO discovery_visits VALUES(?,?,?,?,?,?,?)",
                     (today, "NSE_EQ|INE009A01021", "INFY", 1, now, json.dumps(q_zero), reason_zero))
        conn.execute("INSERT INTO discovery_visits VALUES(?,?,?,?,?,?,?)",
                     (today, "NSE_EQ|INE467B01029", "TCS", 2, now, json.dumps(q_old), reason_old))
        conn.execute("INSERT INTO market_observations VALUES(?,?,?,?,?)",
                     (session["id"], "INFY", now, reason_zero, json.dumps(q_zero)))
        conn.execute("INSERT INTO market_observations VALUES(?,?,?,?,?)",
                     (session["id"], "TCS", now, reason_old, json.dumps(q_old)))
        conn.execute("INSERT INTO session_scan_state VALUES(?,3,'[]',1,'MIXED',?)", (session["id"], now))

        cov = coverage(conn, market, now=now)
        assert cov["quotes_illiquid_no_recent_trade"] == 2
        assert cov["quotes_fetched_ok"] == 2
        assert cov["fresh"] == 0
        assert cov["executable_candidates_count"] == 0

        sv = scan_view(conn, session["id"])
        assert sv["illiquid"] == 2
        assert sv["fresh"] == 0

    discovery = MarketDiscovery(market)
    assert discovery.candidates(store, session["id"]) == []
    # Also verify validate_candidate rejects non-LIVE/illiquid quote
    assert validate_candidate(market, store, {"symbol": "INFY", "price": 1500.0}, {"market": {"indicators": {"completed_bars": 8}}}, None) == "Fresh streaming price unavailable"


def test_task2_configurable_cpu_ram_bounded_tiers_and_pipelining(tmp_path):
    bounds = resource_bounds()
    assert bounds["cpu_count"] >= 1
    assert bounds["max_parallel_batches"] >= 1

    settings = MarketSettings(enabled=True, scan_batch_size=200, scan_parallel_batches=6)
    assert effective_parallel_batches(settings) <= bounds["max_parallel_batches"]
    assert effective_parallel_batches(MarketSettings(enabled=True, scan_batch_size=200, scan_parallel_batches=1)) == 1

    # Verify pipelining: batch 1 commits & sets batch_ready while batch 2 is still blocked
    store = Store(tmp_path / "t2.sqlite")
    market = _StubMarket()
    gate = Event()
    calls = []

    def fake_get(cfg, path, params=None, **kwargs):
        keys = params["instrument_key"].split(",")
        calls.append(keys)
        if "NSE_EQ|INE467B01029" in keys:
            gate.wait(timeout=3)
        now = int(time())
        return {k: _fresh_quote_payload(k, now=now) for k in keys}

    market.get = fake_get
    discovery = MarketDiscovery(market)

    async def run_pipe():
        # Bypass Field(ge=10) only via model_construct for 2-item batch test
        s = MarketSettings.model_construct(
            auth_type="analytics", created=None, expires=None, static_ip_registered=False,
            enabled=True, universe_limit=300, full_depth_limit=40, exchange="NSE",
            scan_batch_size=2, scan_parallel_batches=2, tier_one_size=300,
            scan_interval_seconds=2, rotate_subscriptions=True,
        )
        task = asyncio.create_task(discovery.perform(store, None, s, {"NSE"}, parallel=2))
        await asyncio.wait_for(discovery.batch_ready.wait(), timeout=2)
        assert discovery.revision >= 1
        gate.set()
        await asyncio.wait_for(task, timeout=2)

    asyncio.run(run_pipe())
    assert len(calls) == 2


def test_task4_and_task6_specialist_transparency_and_paper_safety(tmp_path):
    store = Store(tmp_path / "t4_6.sqlite")
    market = _StubMarket()
    providers = Providers()
    router = AIRouter(providers)
    engine = Engine(market, providers, router, MarketDiscovery(market))
    now = int(time())
    authorize(store, SessionSettings(mode="paper", duration="60", manual_buy=True, manual_sell=True), now + 3600, now=now)
    session = active_session(store)

    # Task 4: evaluate_candidate with no eligible models surfaces ROUTE_INELIGIBLE / MISSING_EVIDENCE honestly
    async def run_eval():
        row = {"symbol": "INFY", "price": 1500.0, "momentum_score": 82.0, "spread": 0.001, "turnover": 10_000_000}
        cand_id = enqueue(store, session, row)
        res = await engine.evaluate_candidate(store, engine_config_default(), row, cand_id, allow_entry=True, session_id=session["id"])
        assert res["action"] in {"INCOMPLETE", "HOLD"}
        with store.connect() as conn:
            row_payload = conn.execute("SELECT payload FROM research_tasks WHERE id=?", (cand_id,)).fetchone()
            assert row_payload is not None
            detail = json.loads(row_payload[0])
            assert detail["reason_code"] in {"MISSING_EVIDENCE", "ROUTE_INELIGIBLE", "PROVIDER_FAILED"}

    def engine_config_default():
        return EngineConfig()

    asyncio.run(run_eval())

    # Task 6: emergency stop blocks new BUY, but protective SELL still executes
    with store.connect() as conn:
        conn.execute("INSERT INTO positions(symbol, quantity, average_price, cost_paise, updated_at) VALUES('INFY', 2, 1000.0, 200000, '2026-12-07T00:00:00Z')")
        conn.execute("INSERT INTO managed_positions VALUES('INFY', 990.0, 1100.0)")
    seed_pass(store, "TCS")  # isolate the stop check from the investor gate
    store.set_setting("emergency_stop", "true")
    with pytest.raises(ValueError, match="Emergency stop"):
        execute(store, "TCS", "BUY", 1, 1500.0, request_id=str(uuid4()), session_id=session["id"], quote_observed_at=now)
    exit_fill = execute(store, "INFY", "SELL", 2, 985.0, request_id=str(uuid4()), protective=True, session_id=session["id"], quote_observed_at=now)
    assert exit_fill["status"] == "FILLED"


def test_task8_safety_caps_and_dropped_candidate_visibility(tmp_path):
    store = Store(tmp_path / "t8.sqlite")
    market = _StubMarket()
    providers = Providers()
    router = AIRouter(providers)
    discovery = MarketDiscovery(market)
    engine = Engine(market, providers, router, discovery)
    now = int(time())
    authorize(store, SessionSettings(mode="paper", duration="60", ai_calls=10), now + 3600, now=now)
    session = active_session(store)

    # Save strict safety caps (do not raise)
    save_engine(store, EngineConfig(minimum_score=70, shortlist=1, cooldown=600, max_reviews_per_day=5))

    # Populate 3 active observations: INFY (in cooldown), TCS (below score), WIPRO (eligible)
    prev_id = enqueue(store, session, {"symbol": "INFY", "price": 1550.0, "momentum_score": 82.0, "spread": 0.001, "turnover": 10_000_000})
    with store.connect() as conn:
        conn.execute("UPDATE opportunity_records SET state='REJECTED', completed=? WHERE id=?", (now - 10, prev_id))
        conn.execute("UPDATE research_tasks SET state='completed' WHERE id=?", (prev_id,))
        for sym, key, price, prev in [("INFY", "NSE_EQ|INE009A01021", 1550.0, 1470.0),
                                     ("TCS", "NSE_EQ|INE467B01029", 1470.0, 1470.0),
                                     ("WIPRO", "NSE_EQ|INE075A01022", 520.0, 500.0)]:
            q, reason = quote_data(_fresh_quote_payload(key, price=price, prev=prev, now=now), now)
            assert reason is None
            conn.execute("INSERT INTO market_observations VALUES(?,?,?,?,?)", (session["id"], sym, now, None, json.dumps(q)))
        conn.execute("INSERT INTO session_scan_state VALUES(?,3,'[]',1,'MIXED',?)", (session["id"], now))

    async def run_one_tick():
        shutdown = asyncio.Event()
        task = asyncio.create_task(engine.schedule(store, shutdown))
        await asyncio.sleep(0.25)
        shutdown.set()
        await asyncio.wait_for(task, timeout=2)

    asyncio.run(run_one_tick())
    adm = engine.admission
    assert adm is not None
    assert adm["limit"] == 5
    assert adm["shortlist_cap"] == 1
    assert adm["cooldown_seconds"] == 600
    assert adm["dropped_count"] >= 2
    reasons = {item["symbol"]: item["reason"] for item in adm["dropped_candidates"]}
    assert reasons.get("INFY") == "COOLDOWN"
    assert reasons.get("TCS") == "SCORE_BELOW_THRESHOLD"


def test_task9_long_only_cash_equity_and_configurable_cutoffs(tmp_path):
    store = Store(tmp_path / "t9.sqlite")
    now = int(datetime(2026, 12, 7, 10, 0, tzinfo=IST).timestamp())
    cfg = SessionSettings(
        mode="paper",
        duration="60",
        winddown_minutes=15,
        end_policy="close_intraday",
        strict_cash_hours=True,
        intraday_open="09:20",
        intraday_entry_end="14:45",
        intraday_square_off="15:10",
        manual_sell=True,
    )
    authorize(store, cfg, now + 3600, now=now)
    session = active_session(store)

    # Configurable winddown & square-off cutoffs
    assert entry_cutoff(session) == (now + 3600) - 15 * 60
    assert liquidation_cutoff(session) == (now + 3600) - 15 * 60

    # Long-only: SELL without held position is rejected (no short fills)
    with store.connect() as conn:
        ok, msg = RiskEngine().validate(conn, "INFY", "SELL", 1, 1500.0)
        assert not ok and "held" in msg.lower()
    with pytest.raises(ValueError):
        execute(store, "INFY", "SELL", 1, 1500.0, request_id=str(uuid4()), session_id=session["id"], quote_observed_at=now)


def test_one_slow_role_cannot_spend_other_specialists_first_attempts(tmp_path):
    store = Store(tmp_path / "roles.sqlite")
    identifier = authorize(store, SessionSettings(ai_calls=7), int(time()) + 3600)
    task_id = enqueue(store, active_session(store), {"symbol": "INFY", "price": 100})
    assert claim(store, identifier, ai_slots=7, required_agents=tuple(ROLES))["id"] == task_id
    router = Providers()

    def attempt(agent):
        return router.reserve_session(store, identifier, agent, "INFY", "ollama", ProviderConfig(), 10, 10, work=task_id)

    for _ in range(3):
        assert attempt("Momentum")
    with pytest.raises(ProviderError, match="first attempts"):
        attempt("Momentum")
    for role in (name for name in ROLES if name != "Momentum"):
        assert attempt(role)


def test_protection_uses_verified_bid_fallback_while_new_entries_paused(tmp_path):
    store = Store(tmp_path / "protection.sqlite")
    market = _StubMarket()
    now = time()
    identifier = authorize(store, SessionSettings(mode="paper"), int(now) + 3600)
    seed_pass(store, "INFY", "p0-infy")  # seed: test bypasses engine evaluation
    execute(store, "INFY", "BUY", 2, 100, "p0-infy", managed=(98, 104), session_id=identifier, issuer="INE009A01021")
    store.set_setting("emergency_stop", "true")
    engine = Engine(market, Providers(), discovery=MarketDiscovery(market))
    instrument = "NSE_EQ|INE009A01021"
    market.ticks["INFY"] = {"source": "LIVE", "price": 97.5, "trade_time": now, "instrument_key": instrument}
    market.get = lambda *_args, **_kwargs: {instrument: {
        **_fresh_quote_payload(instrument, price=97.5, prev=98),
        "depth": {"buy": [{"price": 97.45, "quantity": 1}, {"price": 97.35, "quantity": 1}], "sell": []}}}
    engine.protect(store)
    assert [(order["side"], order["price"]) for order in store.orders()] == [("SELL", 97.4), ("BUY", 100)]


@pytest.mark.parametrize("stopped", [False, True])
def test_emergency_stop_halts_autonomous_enqueue(tmp_path, monkeypatch, stopped):
    store = Store(tmp_path / "es.sqlite")
    # the 2500 paper cap cannot cover modelled costs on a 4% target, so admit the candidate to prove enqueue happens when not stopped
    monkeypatch.setattr("backend.engine.precheck_paper_costs", lambda *_a, **_k: {"conclusion": "REVIEW"})
    market = _StubMarket()
    providers = Providers()
    engine = Engine(market, providers, AIRouter(providers), MarketDiscovery(market))
    now = int(time())
    authorize(store, SessionSettings(mode="paper", duration="60", ai_calls=10), now + 3600, now=now)
    session = active_session(store)
    save_engine(store, EngineConfig(minimum_score=70, shortlist=1, cooldown=600, max_reviews_per_day=5))
    with store.connect() as conn:
        q, _ = quote_data(_fresh_quote_payload("NSE_EQ|INE075A01022", price=520.0, prev=500.0, now=now), now)
        conn.execute("INSERT INTO market_observations VALUES(?,?,?,?,?)", (session["id"], "WIPRO", now, None, json.dumps(q)))
        conn.execute("INSERT INTO session_scan_state VALUES(?,1,'[]',1,'MIXED',?)", (session["id"], now))
    store.set_setting("emergency_stop", "true" if stopped else "false")

    async def tick():
        shutdown = asyncio.Event()
        task = asyncio.create_task(engine.schedule(store, shutdown))
        await asyncio.sleep(0.25)
        shutdown.set()
        await asyncio.wait_for(task, timeout=2)

    asyncio.run(tick())
    with store.connect() as conn:
        tasks = conn.execute("SELECT COUNT(*) FROM research_tasks").fetchone()[0]
    assert (engine.admission is None and tasks == 0) if stopped else (engine.admission is not None and tasks > 0)
