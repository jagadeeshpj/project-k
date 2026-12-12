from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from decimal import Decimal
import json
from uuid import UUID, uuid4

import pytest

from backend import rotation, strategy_book
from backend.cash_equity_costs import EquityInstrument
from tests.gate_helpers import seed_pass
from backend.core import Store, execute
from backend.engine import ROLES
from backend.lifecycle import IST, SessionSettings, active_session, authorize, claim, enqueue, reconcile, recover


STAMP = int(datetime(2026, 12, 7, 10, 15, tzinfo=IST).timestamp())
SOURCE = EquityInstrument(exchange="NSE", isin="INE009A01021")
TARGET = EquityInstrument(exchange="NSE", isin="INE467B01029")


class ClockStore(Store):
    def connect(self):
        conn = super().connect()
        conn.create_function("unixepoch", -1, lambda *_: STAMP)
        return conn


@pytest.fixture
def desk(tmp_path):
    store = ClockStore(tmp_path / "rotation.db")
    config = SessionSettings(mode="paper", end_policy="close_intraday", manual_buy=True, manual_sell=True)
    session = authorize(store, config, STAMP + 7200, now=STAMP)
    strategy_book.authorize(store, "intraday", capital_rupees=10000, max_positions=3, max_trade_risk_rupees=250)
    seed_pass(store, "INFY", "rot-infy")  # seed: test bypasses engine evaluation
    execute(store, "INFY", "BUY", 8, 250, "rot-infy", issuer="INE000TEST01", managed=(245, 260), session_id=session, instrument=SOURCE)
    request = rotation.RotationRequest(id=uuid4(), session_id=session, source_symbol="INFY", replacement_symbol="TCS", quantity=3)
    return store, request


def test_reservation_is_idempotent_and_protective_exit_has_priority(desk):
    store, request = desk

    def attempt(proposal):
        try:
            return rotation.reserve(store, proposal)
        except ValueError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        created = [value for value in pool.map(attempt, [request, request.model_copy(update={"id": uuid4()})]) if value]
    assert len(created) == 1
    identical = request.model_copy(update={"id": UUID(created[0]["id"])})
    assert rotation.reserve(store, identical) == created[0]
    with pytest.raises(ValueError, match="reserved"):
        execute(store, "INFY", "SELL", 7, 250)
    execute(store, "INFY", "SELL", 8, 244, protective=True)
    with store.connect() as conn:
        row = conn.execute("SELECT status,reserved_paise FROM paper_rotations").fetchone()
        assert tuple(row) == ("CANCELLED", 0)
        assert reconcile(conn)["unresolved"] == 0


@pytest.fixture
def approval(desk, monkeypatch):
    store, request = desk
    reservation = rotation.reserve(store, request)
    pending = rotation.pending(store, str(request.session_id))["TCS"]
    row = {"symbol": "TCS", "price": 75, "trade_time": STAMP, "momentum_score": 90}
    enqueue(store, active_session(store), row, now=STAMP)
    task = claim(store, str(request.session_id), now=STAMP)
    approved = json.dumps([{"agent": role, "verdict": "BUY", "source": "Recorded fixture", "objections": []} for role in ROLES])
    with store.connect() as conn:
        decision = conn.execute("INSERT INTO decisions(symbol,score,action,reports,created_at) VALUES ('TCS',90,'BUY',?,?)",
                                (approved, datetime.fromtimestamp(STAMP, IST).isoformat())).lastrowid
        conn.execute("INSERT INTO research_decisions VALUES (?,?)", (task["id"], decision))
        conn.execute("UPDATE opportunity_records SET state='APPROVED',evidence_at=? WHERE id=?", (STAMP, task["id"]))
    seed_pass(store, "TCS", task["id"])  # seed: test bypasses engine evaluation
    monkeypatch.setattr(rotation, "historical_samples", lambda *_: {
        "slot": 615, "from": "2026-10-26", "to": "2026-12-04", "samples": [(Decimal(-700), Decimal(800))] * 25,
    })
    ticks = {"INFY": {"price": 250}, "TCS": {"price": 75}}
    books = {
        symbol: {"at": STAMP, "bid": tick["price"] - .02, "ask": tick["price"] + .02, "bid_quantity": 200,
                 "ask_quantity": 200, "spread": .001, "lower_circuit": tick["price"] * .9, "upper_circuit": tick["price"] * 1.1}
        for symbol, tick in ticks.items()
    }
    monkeypatch.setattr(rotation, "reviewed_books", lambda *_: (ticks, books, TARGET))
    return store, pending, task["id"], row, reservation["id"]


def test_rotation_spends_only_confirmed_net_proceeds(approval):
    store, pending, candidate, row, identifier = approval
    fill = rotation.run_rotation(store, None, pending, candidate, row, {}, 20_000)
    assert fill["status"] == "FILLED"
    with store.connect() as conn:
        result = conn.execute("SELECT * FROM paper_rotations WHERE id=?", (identifier,)).fetchone()
        assert result["status"] == "COMPLETED" and result["entry_order"] == fill["id"]
        assert fill["sizing"]["settlement_paise"] <= result["proceeds"]
        assert result["reserved_paise"] == 0
        assert conn.execute("SELECT quantity FROM positions WHERE symbol='INFY'").fetchone()[0] == 5
        assert reconcile(conn)["unresolved"] == 0
    with pytest.raises(ValueError, match="changed"):
        rotation.run_rotation(store, None, pending, candidate, row, {}, 20_000)
    assert len(store.orders()) == 3


def test_restart_after_exit_releases_proceeds_without_buy(approval, monkeypatch):
    store, pending, candidate, row, identifier = approval
    original = rotation.reviewed_books
    calls = 0

    def interrupt(*args):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("interrupted after confirmed sale")
        return original(*args)

    monkeypatch.setattr(rotation, "reviewed_books", interrupt)
    with pytest.raises(RuntimeError):
        rotation.run_rotation(store, None, pending, candidate, row, {}, 20_000)
    with store.connect() as conn:
        before = reconcile(conn)
        assert before["reserved_cash_paise"] > 0 and before["unresolved"] == 0
    recover(store, now=STAMP + 1)
    with store.connect() as conn:
        after = reconcile(conn)
        assert after["reserved_cash_paise"] == 0 and after["cash_paise"] == before["cash_paise"]
        assert conn.execute("SELECT status FROM paper_rotations WHERE id=?", (identifier,)).fetchone()[0] == "CANCELLED"
    assert len(store.orders()) == 2 and active_session(store) is None
