"""Item 1: Reproduce and verify Engine/AIRouter per-review isolation under 4x concurrency."""

from __future__ import annotations

import asyncio
import json
from time import time

from backend.ai_router import AIRouter, ModelProfile, RouterSettings
from backend.core import Store
from backend.engine import Engine, EngineConfig, save_engine
from backend.lifecycle import SessionSettings, active_session, authorize


def _setup_store_and_session(tmp_path):
    store = Store(tmp_path / "race.sqlite")
    now = int(time())
    save_engine(
        store,
        EngineConfig(
            running=True,
            mode="paper",
            allow_cloud_market_evidence=True,
            allow_cloud_public_news=True,
            clarification_rounds=0,
        ),
    )
    authorize(store, SessionSettings(mode="paper", duration="60", ai_calls=200), now + 3600, now=now)
    session = active_session(store)
    return store, session


class _StubMarket:
    connection = "CONNECTED"
    lock = __import__("threading").Lock()
    catalog = {}
    instruments = {}

    def quote_snapshot(self):
        return {}, None


def test_four_concurrent_reviews_no_visible_or_assignment_leak(tmp_path):
    """Run 4 Critical Review calls concurrently with distinct evidence scopes & providers.

    Each call MUST record its own `visible` evidence set and its own `router.assignments`
    provider/model attribution keyed by `(review_id, role)` — zero cross-talk.
    """
    store, session = _setup_store_and_session(tmp_path)

    # Register 2 distinct free local/compatible-style providers or stub AIRouter.complete directly
    class _StaggeredRouter:
        def __init__(self):
            self.assignments = {}
            self.inflight = {}

        async def complete(
            self,
            _store,
            agent,
            _prompt,
            _evidence,
            validator,
            *,
            work=None,
            external=None,
            external_validator=None,
            research_id=None,
            **kwargs,
        ):
            # Extract review id from work (e.g. "rev-0:SYM0")
            rid = str(work or "").split(":", 1)[0]
            idx = int(rid.split("-")[1])
            prov = f"prov-{idx}"
            mod = f"model-{idx}"
            ev_keys = sorted(kwargs.get("output_schema", {}).get("properties", {}).keys())
            raw = json.dumps({
                "decision": "HOLD",
                "evidence": ["market"] if idx % 2 == 0 else ["market", "fundamental"],
                "rationale": f"review {idx}",
                "limitations": "test",
                "objections": [f"obj-{idx}"],
                "flag_reviews": [],
                "objections_checked": [f"chk-{idx}"],
                "unresolved_risks": [],
            })
            # Stagger finish order so review 3 overwrites shared keys while review 0 is suspended!
            await asyncio.sleep((3 - idx) * 0.03)
            visible_set = {"market"} if idx % 2 == 0 else {"market", "fundamental"}
            parsed = validator(raw, visible_set)
            # Legacy routers write assignments[agent]; keyed routers write assignments[(work, agent)]
            # Simulate writing attribution scoped by work if Engine passes review_id, else role.
            meta = {"provider": prov, "model": mod, "latency_ms": idx * 10, "attempts": 1}
            if work:
                self.assignments[(work, agent)] = meta
            else:
                self.assignments[agent] = meta
            return parsed, meta

    router = _StaggeredRouter()
    engine = Engine(_StubMarket(), providers=None, router=router)

    async def run_four():
        async def one(idx: int):
            ev = {
                "symbol": f"SYM{idx}",
                "issuer": f"INE00000000{idx}",
                "evidence": (
                    {"market": {"indicators": {"return_pct": 1.0}}}
                    if idx % 2 == 0
                    else {
                        "market": {"indicators": {"return_pct": 1.0}},
                        "fundamental": {"ratios": [{"name": "P/E", "company_value": 12.0}]},
                    }
                ),
                "issues": {},
                "investor_analysis": {"red_flags": []},
            }
            rid = f"rev-{idx}"
            await engine.review(
                store,
                "Critical Review",
                "ollama",
                ev,
                5,
                session_id=session["id"],
                work=rid,
            )
            return rid, idx

        return await asyncio.gather(*(one(i) for i in range(4)))

    results = asyncio.run(run_four())
    # Verify per-review keyed visibility & attribution!
    for rid, idx in results:
        expected_vis = {"market"} if idx % 2 == 0 else {"market", "fundamental"}
        assert engine.get_visible(rid, "Critical Review") == expected_vis, (
            f"Review {rid} visible scope leaked: got {engine.get_visible(rid, 'Critical Review')}, expected {expected_vis}"
        )
        route = engine.get_route_assignment(rid, "Critical Review")
        assert route.get("provider") == f"prov-{idx}", (
            f"Review {rid} provider leaked: got {route.get('provider')}, expected prov-{idx}"
        )
        assert route.get("model") == f"model-{idx}", (
            f"Review {rid} model leaked: got {route.get('model')}, expected model-{idx}"
        )
        engine.clear_review_state(rid)
        assert engine.get_visible(rid, "Critical Review") is None
        assert engine.get_route_assignment(rid, "Critical Review") == {}

    # No lingering active / visible entries after cleanup
    assert not engine._review_visible
    assert not engine._review_assignments
