"""MR-50 + performance package 6: sealed role reports and independent, bounded role work across symbols.

Mocked providers only (no network). Every timing here is a fixture measurement, never live performance.
"""
import asyncio
import json
from time import monotonic, time

from backend.ai_providers import ProviderConfig, Providers
from backend.ai_router import AIRouter, RouterSettings
from backend.core import Store
from backend.engine import ROLES, SEAL_SECONDS, Engine, seal, sealed_quorum, sealed_votes
from backend.research import ResearchService, RoleBoard
from backend.research_state import ResearchSettings, begin

SYMBOLS = ["AAA", "BBB", "CCC", "DDD", "EEE"]
KEY = {"News": "news", "Fundamental Research": "fundamental"}
DISSENT = {("CCC", "Fundamental Research"): "HOLD", ("EEE", "News"): "REJECT"}  # fixed dissent keeps the comparison honest
CLEAN = {"earnings": {"data_state": "FRESH", "age_days": 40, "reporting_period_end": "2026-09-30"}, "red_flags": []}


def votes(snapshot="s1", symbol="AAA"):
    return [seal({"agent": role, "state": "APPROVE", "objections": []}, owner="r1", symbol=symbol, snapshot=snapshot,
                 attempt=f"a-{role}") for role in ROLES]


def test_sealed_report_is_immutable():
    reports = votes()
    reports[0] = {**reports[0], "cached": True}  # the reuse marker is not an edit
    assert sealed_quorum(reports, "AAA", "s1")
    hold = seal({"agent": "News", "state": "HOLD", "objections": ["thin"]}, owner="r1", symbol="AAA", snapshot="s1", attempt="x")
    assert not sealed_quorum([reports[0], {**hold, "state": "APPROVE", "objections": []}, *reports[2:]], "AAA", "s1")
    reports[3]["objections"].append("added after submission")
    assert "Quantitative" not in sealed_votes(reports, "AAA", "s1")
    assert not sealed_quorum(reports, "AAA", "s1")


def test_stale_snapshot_reports_never_count():
    assert sealed_votes(votes("s1"), "AAA", "s2") == {}
    assert sealed_votes(votes("s1", symbol="BBB"), "AAA", "s1") == {}
    assert not sealed_quorum(votes(), "AAA", "s1", now=time() + SEAL_SECONDS + 1)  # expired
    assert not sealed_quorum([*votes(), votes()[0]], "AAA", "s1")  # two Momentum reports: ambiguous, never five distinct


def test_four_sealed_plus_one_late_report_from_another_snapshot_is_no_entry():
    current, late = votes("s1")[:4], votes("s2")[4]
    assert not sealed_quorum([*current, late], "AAA", "s1")
    assert not sealed_quorum([*current, late], "AAA", "s2")
    assert sealed_quorum([*current, votes("s1")[4]], "AAA", "s1")


def test_paper_entry_needs_five_reports_sealed_on_the_current_evidence(tmp_path, monkeypatch):
    import backend.engine as engine_module
    from tests.test_autonomous_five_specialists import no_order, run

    original = engine_module.apply_news_policy

    def late_evidence(reviews, refs):
        refs["market"]["late_tick"] = 101  # evidence changed after the five reports were sealed
        return original(reviews, refs)

    monkeypatch.setattr(engine_module, "apply_news_policy", late_evidence)
    store, result = run(tmp_path, monkeypatch)
    assert result["action"] != "BUY"
    no_order(store)


class SlowProviders(Providers):
    """Fixture provider: fixed latency, records every call and the overlap it saw."""

    def __init__(self, delay=0.0):
        super().__init__()
        self.delay, self.gate, self.board = delay, None, None
        self.calls, self.inflight = [], []
        self.peak = self.peak_symbols = self.peak_leased_symbols = 0

    async def complete(self, store, name, prompt, evidence, max_tokens=400, model=None, *, agent=None, **_):
        entry = (evidence["symbol"], agent)
        self.calls.append(entry)
        self.inflight.append(entry)
        self.peak = max(self.peak, len(self.inflight))
        self.peak_symbols = max(self.peak_symbols, len({symbol for symbol, _ in self.inflight}))
        if self.board:
            self.peak_leased_symbols = max(self.peak_leased_symbols, len({lease[2] for lease in self.board.leases.values()}))
        try:
            if self.gate:
                await self.gate.wait()
            await asyncio.sleep(self.delay)
        finally:
            self.inflight.remove(entry)
        body = {"decision": DISSENT.get(entry, "APPROVE"), "evidence": [KEY.get(agent, "market")],
                "rationale": "Fixture evidence evaluated.", "limitations": "Controlled test.", "objections": []}
        if agent == "Critical Review":
            body["flag_reviews"] = []
            body["objections_checked"] = ["fixture risk check"]
            body["unresolved_risks"] = []
        return json.dumps(body)


class Market:
    connection = "DISCONNECTED"

    def quote_snapshot(self):
        return {}, "DISCONNECTED"


async def evidence(_store, row, *, historical):
    return {"symbol": row["symbol"], "issuer": "INE000000001", "investor_analysis": CLEAN, "evidence": {
        "market": historical, "news": {"articles": []}, "fundamental": {"source": "Controlled disclosure"},
        "public_intelligence": [{"category": "results", "items": []}, {"category": "distress", "items": []}]}}


def service_for(tmp_path, name, slots=1, delay=0.0):
    store = Store(tmp_path / f"{name}.db")
    store.set_setting("ai_provider:ollama", ProviderConfig(enabled=True, model="research-local", concurrency=slots).model_dump_json())
    store.set_setting("ai_router", RouterSettings(profiles=[{"provider": "ollama", "model": "research-local", "tier": "free",
                                                            "complex": True}]).model_dump_json())
    providers = SlowProviders(delay)
    engine = Engine(Market(), providers, AIRouter(providers))
    engine.evidence = evidence
    service = ResearchService(engine.market, engine)
    providers.board = service.board
    return store, providers, service


def seed(store, settings, symbols):
    identifier = begin(store, settings)
    with store.connect() as conn:
        conn.execute("UPDATE research_runs SET calendar='{}' WHERE id=?", (identifier,))
        conn.executemany("""INSERT INTO historical_screen(run_id,symbol,instrument_key,name,state,score,at,metrics)
                         VALUES(?,?,?,?,'RANKED',?,1,?)""",
                         [(identifier, symbol, f"NSE_EQ|INE{index:07d}01", symbol, 60 - index,
                           json.dumps({"close": 100 + index, "session_date": "2026-12-04"})) for index, symbol in enumerate(symbols)])
    return identifier


def rows(store, identifier):
    with store.connect() as conn:
        run = conn.execute("SELECT * FROM research_runs WHERE id=?", (identifier,)).fetchone()
        return run, {item["symbol"]: item for item in conn.execute("SELECT * FROM historical_screen WHERE run_id=?", (identifier,))}


def findings(store, identifier):
    with store.connect() as conn:
        return {item["symbol"]: (item["state"], item["summary"], json.loads(item["reports"]))
                for item in conn.execute("SELECT * FROM historical_findings WHERE run_id=?", (identifier,))}


def decisions(store, identifier):
    return {symbol: (state, summary, sorted((report["agent"], report["state"]) for report in reports))
            for symbol, (state, summary, reports) in findings(store, identifier).items()}


def test_duplicate_role_task_across_broad_and_focused_runs_makes_one_provider_call(tmp_path):
    store, providers, service = service_for(tmp_path, "dedupe")
    broad = seed(store, ResearchSettings(mode="auto", ai_calls=100), ["AAA"])
    focused = seed(store, ResearchSettings(mode="individual", symbols=["AAA"], ai_calls=100), ["AAA"])
    (broad_run, broad_items), (focus_run, focus_items) = rows(store, broad), rows(store, focused)
    assert broad_run["state"] == focus_run["state"] == "RUNNING"

    async def run():
        providers.gate = asyncio.Event()
        both = asyncio.gather(service.analyse(store, broad_run, broad_items["AAA"]), service.analyse(store, focus_run, focus_items["AAA"]))
        await asyncio.sleep(.2)  # both runs have submitted before the first call returns
        providers.gate.set()
        await both

    asyncio.run(run())
    assert sorted(providers.calls) == sorted(("AAA", role) for role in ROLES)
    broad_reports, focus_reports = findings(store, broad)["AAA"][2], findings(store, focused)["AAA"][2]
    assert len(broad_reports) == len(focus_reports) == 5
    assert {(r["agent"], r["attempt"], r["snapshot"]) for r in broad_reports} == {(r["agent"], r["attempt"], r["snapshot"]) for r in focus_reports}
    assert all(report["state"] in {"APPROVE", "HOLD", "REJECT"} for report in focus_reports)


def test_emergency_stop_stops_new_role_tasks(tmp_path):
    store, providers, service = service_for(tmp_path, "estop")
    identifier = seed(store, ResearchSettings(mode="auto", ai_calls=100), ["AAA", "BBB"])
    run_row, items = rows(store, identifier)

    async def run():
        providers.gate = asyncio.Event()
        first = asyncio.create_task(service.analyse(store, run_row, items["AAA"]))
        while not providers.calls:
            await asyncio.sleep(.01)
        second = asyncio.create_task(service.analyse(store, run_row, items["BBB"]))
        await asyncio.sleep(.1)  # BBB's role tasks now wait behind AAA's in each role queue
        store.set_setting("emergency_stop", "true")
        providers.gate.set()
        await asyncio.gather(first, second)

    asyncio.run(run())
    assert {symbol for symbol, _ in providers.calls} == {"AAA"}
    state, _, reports = findings(store, identifier)["BBB"]
    assert state == "FAILED" and len(reports) == 5
    assert all(report["state"] == "INCOMPLETE" and "Emergency Stop" in report["rationale"] for report in reports)


def test_restart_releases_leases_and_late_results_never_seal():
    async def run():
        board = RoleBoard()
        started, release = asyncio.Event(), asyncio.Event()

        async def call(_attempt):
            started.set()
            await release.wait()
            return {"agent": "Momentum", "state": "APPROVE", "objections": []}

        pending = asyncio.create_task(board.submit("r1", "AAA", "s1", "Momentum", call, 30))
        await started.wait()
        assert len(board.leases) == 1 and board.status()["Momentum"]["symbol"] == "AAA"
        board.revoke("r1")  # the run stopped: its in-flight attempt is fenced off and cancelled
        assert (await pending)["state"] == "INCOMPLETE" and not board.leases

        async def instant(_attempt):
            return {"agent": "Momentum", "state": "APPROVE", "objections": []}

        expired = await board.submit("r1", "AAA", "s1", "Momentum", instant, -1)
        assert expired["state"] == "INCOMPLETE" and "lease" in expired["rationale"]

        started.clear()
        again = asyncio.create_task(board.submit("r1", "AAA", "s1", "Momentum", call, 30))
        await started.wait()
        await asyncio.gather(*board.close(), return_exceptions=True)  # shutdown/restart
        assert (await again)["state"] == "INCOMPLETE"
        assert not board.leases and not board.shared

    asyncio.run(run())


def measure(tmp_path, name, *, slots, delay, serial=False):
    """One broad run, five ranked stocks x five roles. Returns wall seconds, provider stats and the persisted decisions."""
    store, providers, service = service_for(tmp_path, name, slots, delay)
    identifier = seed(store, ResearchSettings(mode="auto", shortlist=5, ai_calls=100,
                                              performance_profile="live" if serial else "balanced"), SYMBOLS)

    async def run():
        shutdown = asyncio.Event()
        started = monotonic()
        worker = asyncio.create_task(service.worker(store, shutdown))
        try:
            while rows(store, identifier)[0]["state"] == "RUNNING":
                await asyncio.sleep(.01)
            return monotonic() - started
        finally:
            shutdown.set()
            service.wake.set()
            await worker

    wall = asyncio.run(run())
    return {"wall_s": round(wall, 2), "calls": len(providers.calls), "unique_calls": len(set(providers.calls)),
            "peak_provider_calls": providers.peak, "peak_call_symbols": providers.peak_symbols,
            "peak_leased_symbols": providers.peak_leased_symbols, "decisions": decisions(store, identifier),
            "state": rows(store, identifier)[0]["state"]}


def test_one_slot_serializes_two_slots_overlap_and_decisions_match_serial_path(tmp_path):
    # Wall time is reported from a 2 s/call run (see measure); here synchronous SQL overhead would swamp a short delay.
    serial = measure(tmp_path, "serial", slots=1, delay=.05, serial=True)
    one = measure(tmp_path, "one", slots=1, delay=.05)
    two = measure(tmp_path, "two", slots=2, delay=.05)
    for result in (serial, one, two):
        assert result["state"] == "COMPLETED"
        assert result["calls"] == result["unique_calls"] == 25
        assert len(result["decisions"]) == 5
    assert serial["peak_provider_calls"] == 1 and serial["peak_leased_symbols"] == 1
    assert one["peak_provider_calls"] == 1  # one route: provider calls serialize safely
    assert one["peak_leased_symbols"] >= 2  # ...while role tasks (tracked apart from slots) already span stocks
    assert two["peak_provider_calls"] == 2 and two["peak_call_symbols"] == 2  # two slots: calls overlap across stocks
    assert one["decisions"] == two["decisions"] == serial["decisions"]
    assert serial["decisions"]["CCC"][2] != serial["decisions"]["AAA"][2]  # the fixed dissent survived
