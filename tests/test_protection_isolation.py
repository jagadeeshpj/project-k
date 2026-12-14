"""S6 (protection never depends on AI), MR-35/C19 (time exit with a missing tick is listed as waiting) and
MR-32/S3 (N consecutive evidence-layer failures pause new admission; protection keeps running)."""
import asyncio
import json
from time import time
from types import SimpleNamespace

import pytest

from backend.ai_providers import ProviderError, Providers
from backend.ai_router import AIRouter
from backend.core import Store, execute
from backend.engine import Engine, EngineConfig, save_engine
from backend.lifecycle import SessionSettings, authorize
from backend.upstox import MarketError
from tests.gate_helpers import seed_pass

DAY = 86400


class FakeMarket:
    connection = "CONNECTED"

    def __init__(self):
        self.ticks = {}
        self.instruments = {}
        self.lock = asyncio.Lock()

    def quote_snapshot(self):
        return dict(self.ticks), "UPSTOX"

    def symbol_key(self, *_):
        raise MarketError("instrument master unavailable")


class _Down(Providers):
    """Every AI provider is unavailable: any call at all is an error the test must never see in protection."""

    def __getattribute__(self, name):
        if name in {"review", "complete", "chat", "call"}:
            raise ProviderError("AI unavailable")
        return super().__getattribute__(name)


def _held(tmp_path, *, stop=98.0, target=104.0, age_days=0):
    store = Store(tmp_path / "protect.sqlite")
    session = authorize(store, SessionSettings(mode="paper"), int(time()) + 3600)
    seed_pass(store, "INFY", "iso-infy")
    execute(store, "INFY", "BUY", 2, 100, "iso-infy", managed=(stop, target), session_id=session, issuer="INE009A01021")
    with store.connect() as conn:
        conn.execute("INSERT OR REPLACE INTO paper_position_strategy VALUES('INFY',?,?)",
                     ("swing" if age_days else "intraday", int(time()) - age_days * DAY))
    return store


def _engine(*, ai_down=True):
    market = FakeMarket()
    providers = _Down() if ai_down else Providers()
    engine = Engine(market, providers, AIRouter(providers))

    async def boom(*_a, **_k):
        raise ProviderError("AI unavailable")

    engine.review = boom
    return engine, market


def _sells(store):
    return [order for order in store.orders() if order["side"] == "SELL"]


@pytest.mark.parametrize("price,age_days", [(97.0, 0), (105.0, 0), (100.0, 40)], ids=["stop", "target", "time-exit"])
def test_protective_exit_fires_with_every_ai_provider_down(tmp_path, price, age_days):
    store = _held(tmp_path, age_days=age_days)
    engine, market = _engine()
    market.ticks["INFY"] = {"source": "LIVE", "price": price, "trade_time": time()}
    engine.protect(store)
    assert len(_sells(store)) == 1 and engine.protection_waiting == ()
    with store.connect() as conn:
        assert conn.execute("SELECT quantity FROM positions WHERE symbol='INFY'").fetchone() is None


def test_time_exit_with_missing_tick_is_waiting_never_filled_then_exits_once(tmp_path):
    store = _held(tmp_path, age_days=40)
    engine, market = _engine()
    engine.protect(store)  # no tick at all
    assert engine.protection_waiting == ("INFY",) and _sells(store) == []
    market.ticks["INFY"] = {"source": "REST_OBSERVED", "price": 100.0, "trade_time": time()}  # not LIVE
    engine.protect(store)
    assert engine.protection_waiting == ("INFY",) and _sells(store) == []
    market.ticks["INFY"] = {"source": "LIVE", "price": 100.0, "trade_time": time()}
    engine.protect(store)
    assert len(_sells(store)) == 1 and engine.protection_waiting == ()
    engine.protect(store)
    assert len(_sells(store)) == 1


def test_holding_inside_its_band_with_no_tick_and_no_exit_due_is_not_listed(tmp_path):
    store = _held(tmp_path, age_days=1)
    engine, _ = _engine()
    engine.protect(store)
    assert engine.protection_waiting == () and _sells(store) == []


# ---- MR-32: evidence-layer failure counter ----

def _failures(store, engine, count, *, exc=True):
    async def go():
        async def failing(*_a, **_k):
            if exc:
                raise MarketError("evidence layer down")
            return {"symbol": "INFY", "issuer": "X", "evidence": {}, "issues": {}}

        engine.evidence = failing
        for index in range(count):
            with pytest.raises(MarketError) if exc else _nullcontext():
                await engine.evaluate_candidate(store, EngineConfig(), {"symbol": "INFY", "price": 100.0, "momentum_score": 80, "strategy": "intraday"},
                                                f"cand-{index}", allow_entry=False, session_id=None)

    asyncio.run(go())


class _nullcontext:
    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def _warnings(store):
    with store.connect() as conn:
        return conn.execute("SELECT category,severity,message FROM workstation_events WHERE type='RISK_WARNING' "
                            "AND message LIKE '%vidence%'").fetchall()


@pytest.mark.parametrize("exc", [True, False], ids=["raises", "empty"])
def test_consecutive_evidence_failures_publish_one_warning_and_pause_admission(tmp_path, exc):
    store = Store(tmp_path / "ev.sqlite")
    engine, _ = _engine()
    _failures(store, engine, 2, exc=exc)
    assert not engine.evidence_paused(store) and _warnings(store) == []
    _failures(store, engine, 3, exc=exc)  # 5 failures in total: still ONE warning
    assert engine.evidence_paused(store)
    rows = _warnings(store)
    assert len(rows) == 1 and rows[0]["category"] == "system"


def test_success_resets_the_counter_and_clears_the_pause(tmp_path):
    store = Store(tmp_path / "ev.sqlite")
    engine, _ = _engine()
    _failures(store, engine, 2)
    engine.note_evidence(store, True)
    _failures(store, engine, 2)
    assert not engine.evidence_paused(store)
    _failures(store, engine, 1)
    assert engine.evidence_paused(store)
    engine.note_evidence(store, True)
    assert not engine.evidence_paused(store)


def test_manual_resume_and_configurable_limit(tmp_path):
    store = Store(tmp_path / "ev.sqlite")
    save_engine(store, EngineConfig(evidence_failure_limit=1))
    engine, _ = _engine()
    _failures(store, engine, 1)
    assert engine.evidence_paused(store)
    engine.resume_evidence(store)
    assert not engine.evidence_paused(store)


def test_paused_evidence_layer_blocks_admission_but_protection_keeps_running(tmp_path):
    store = _held(tmp_path, age_days=0)
    engine, market = _engine()
    save_engine(store, EngineConfig(evidence_failure_limit=1))
    engine.note_evidence(store, False)
    assert engine.evidence_paused(store)

    async def tick():
        shutdown = asyncio.Event()
        task = asyncio.create_task(engine.schedule(store, shutdown))
        await asyncio.sleep(0.25)
        shutdown.set()
        await asyncio.wait_for(task, timeout=2)

    engine.discovery = SimpleNamespace(revision=0, candidates=lambda *_: pytest.fail("admission must not run"), batch_ready=None)
    asyncio.run(tick())
    assert engine.admission is None and engine.error is None
    engine.discovery = None  # protection without depth sweep: fills at the verified tick
    market.ticks["INFY"] = {"source": "LIVE", "price": 90.0, "trade_time": time()}
    engine.protect(store)
    assert len(_sells(store)) == 1
