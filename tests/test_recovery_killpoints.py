"""Kill-point matrix (MR-34, 06-rotation-safety A.6): crash at every rotation transition and paper-fill commit
point, then a NEW Store instance + lifecycle.recover(). Only the 4 persisted rotation statuses exist."""

import json
import sqlite3

import pytest

from backend import rotation
from backend import core
from backend.core import Store, execute
from backend.lifecycle import SessionSettings, active_session, authorize, reconcile, recover

from tests.test_rotation import STAMP, ClockStore, approval, desk  # noqa: F401  (fixtures)


class Crash(Exception):
    pass


DIED = (Crash, sqlite3.ProgrammingError)  # a closed connection surfaces as ProgrammingError on exit


def crash_on_audit(mp, event):
    real = Store.audit

    def audit(self, name, detail, conn=None):
        if name == event and conn is not None:
            raise Crash(event)
        return real(self, name, detail, conn)

    mp.setattr(Store, "audit", audit)


def crash_fill(mp, side, *, close=False, after=True):
    """Crash inside commit_paper_fill's caller transaction (optionally by abruptly closing the connection)."""
    real = core.commit_paper_fill

    def fill(store, conn, symbol, fill_side, *args, **kwargs):
        if fill_side != side:
            return real(store, conn, symbol, fill_side, *args, **kwargs)
        result = real(store, conn, symbol, fill_side, *args, **kwargs) if after else None
        if close:
            conn.close()
        raise Crash("fill " + side)

    mp.setattr(core, "commit_paper_fill", fill)


def land(path, **kwargs):
    """New process: fresh Store + recover(); return the settled ledger view and assert S4/S5 invariants."""
    fresh = ClockStore(path)
    recover(fresh, now=STAMP + 1)
    with fresh.connect() as conn:
        account = reconcile(conn)
        orders = [dict(row) for row in conn.execute("SELECT * FROM orders ORDER BY id")]
        rotations = [dict(row) for row in conn.execute("SELECT * FROM paper_rotations")]
        positions = {row["symbol"]: row["quantity"] for row in conn.execute("SELECT symbol,quantity FROM positions")}
        intents = conn.execute("SELECT COUNT(*) FROM execution_intents WHERE state NOT IN ('FILLED','REJECTED','CANCELLED')").fetchone()[0]
        sessions = [row[0] for row in conn.execute("SELECT state FROM trading_sessions")]
    assert account["unresolved"] == 0 and account["reserved_cash_paise"] == 0 and intents == 0
    assert active_session(fresh) is None and "ACTIVE" not in sessions  # S5: authorization is never resumed
    assert not rotation.pending(fresh, "any")
    assert all(item["status"] in ("COMPLETED", "CANCELLED") for item in rotations)
    return fresh, account, orders, rotations, positions


def cash_from_orders(opening, orders):
    return opening + sum((o["price_paise"] * o["quantity"] - o["fee_paise"]) if o["side"] == "SELL"
                         else -(o["price_paise"] * o["quantity"] + o["fee_paise"]) for o in orders)


def snapshot_cash(store):
    with store.connect() as conn:
        return reconcile(conn)["cash_paise"], len(store.orders())


def throws(value):
    def raiser(*_, **__):
        raise Crash(value)
    return raiser


def test_kill_inside_reserve_leaves_no_row(desk, monkeypatch):
    store, request = desk
    with monkeypatch.context() as mp:
        crash_on_audit(mp, "paper_rotation_authorized")
        with pytest.raises(Crash):
            rotation.reserve(store, request)
    _, _, orders, rotations, positions = land(store.path)
    assert rotations == [] and len(orders) == 1 and positions == {"INFY": 8}


def test_kill_after_reserve_commit_cancels_and_releases_shares(desk):
    store, request = desk
    rotation.reserve(store, request)
    _, _, orders, rotations, positions = land(store.path)
    assert [r["status"] for r in rotations] == ["CANCELLED"] and len(orders) == 1 and positions == {"INFY": 8}


def test_connection_closed_abruptly_mid_reserve_rolls_back(desk, monkeypatch):
    store, request = desk
    real = rotation.strategy_book.guard

    def closing(conn, *args, **kwargs):
        real(conn, *args, **kwargs)
        conn.close()
        raise Crash("connection lost")

    with monkeypatch.context() as mp:
        mp.setattr(rotation.strategy_book, "guard", closing)
        with pytest.raises(DIED):
            rotation.reserve(store, request)
    _, _, orders, rotations, _ = land(store.path)
    assert rotations == [] and len(orders) == 1


@pytest.mark.parametrize("point", ["fill", "fill-closed", "transition", "transition-audit"])
def test_kill_inside_phase_one_rolls_back_to_exit_reserved_then_cancelled(approval, monkeypatch, point):
    store, pending, candidate, row, identifier = approval
    cash0, _ = snapshot_cash(store)
    with monkeypatch.context() as mp:
        if point.startswith("fill"):
            crash_fill(mp, "SELL", close=point == "fill-closed")
        elif point == "transition":
            real = rotation.update
            mp.setattr(rotation, "update", lambda *a, **k: throws("t")() if a[3] == "PROCEEDS_RESERVED" else real(*a, **k))
        else:
            crash_on_audit(mp, "paper_rotation_transition")
        with pytest.raises(DIED):
            rotation.run_rotation(store, None, pending, candidate, row, {}, 20_000)
    with ClockStore(store.path).connect() as conn:  # the crash rolled the SELL back: still EXIT_RESERVED
        assert conn.execute("SELECT status FROM paper_rotations WHERE id=?", (identifier,)).fetchone()[0] == "EXIT_RESERVED"
    _, account, orders, rotations, positions = land(store.path)
    assert [r["status"] for r in rotations] == ["CANCELLED"] and len(orders) == 1  # no sell, no double fill
    assert positions == {"INFY": 8} and account["cash_paise"] == cash0


@pytest.mark.parametrize("point", ["fill", "fill-closed", "transition", "transition-audit"])
def test_kill_inside_phase_two_keeps_cash_and_never_resumes_buy(approval, monkeypatch, point):
    store, pending, candidate, row, identifier = approval
    cash0, _ = snapshot_cash(store)
    with monkeypatch.context() as mp:
        if point.startswith("fill"):
            crash_fill(mp, "BUY", close=point == "fill-closed")
        elif point == "transition":
            real = rotation.update
            mp.setattr(rotation, "update", lambda *a, **k: throws("t")() if a[3] == "COMPLETED" else real(*a, **k))
        else:  # the COMPLETED transition's audit is the 2nd paper_rotation_transition of this run
            real_audit, calls = Store.audit, {"n": 0}

            def audit(self, name, detail, conn=None):
                if name == "paper_rotation_transition":
                    calls["n"] += 1
                    if calls["n"] == 2:
                        raise Crash("audit")
                return real_audit(self, name, detail, conn)

            mp.setattr(Store, "audit", audit)
        with pytest.raises(DIED):
            rotation.run_rotation(store, None, pending, candidate, row, {}, 20_000)
    with ClockStore(store.path).connect() as conn:  # phase 1 committed on its own: PROCEEDS_RESERVED survives
        assert conn.execute("SELECT status FROM paper_rotations WHERE id=?", (identifier,)).fetchone()[0] == "PROCEEDS_RESERVED"
        before_cash = reconcile(conn)["cash_paise"]
    _, account, orders, rotations, positions = land(store.path)
    assert [r["status"] for r in rotations] == ["CANCELLED"]
    assert [o["side"] for o in orders] == ["BUY", "SELL"] and "TCS" not in positions  # no buy resumed
    assert account["cash_paise"] == before_cash == cash_from_orders(cash0, orders[1:]) and positions == {"INFY": 5}


def test_kill_after_completed_commit_is_terminal_and_not_refilled(approval):
    store, pending, candidate, row, identifier = approval
    rotation.run_rotation(store, None, pending, candidate, row, {}, 20_000)
    _, _, orders, rotations, positions = land(store.path)
    assert [r["status"] for r in rotations] == ["COMPLETED"] and len(orders) == 3
    assert positions["INFY"] == 5 and positions["TCS"] > 0
    with pytest.raises(ValueError, match="changed"):
        rotation.run_rotation(ClockStore(store.path), None, pending, candidate, row, {}, 20_000)
    assert len(ClockStore(store.path).orders()) == 3


def test_kill_inside_plain_paper_fill_rolls_back_ledger(desk, monkeypatch):
    store, _ = desk
    cash0, _ = snapshot_cash(store)
    with monkeypatch.context() as mp:
        crash_on_audit(mp, "paper_order_filled")
        with pytest.raises(Crash):
            execute(store, "INFY", "SELL", 8, 244, protective=True)
    _, account, orders, _, positions = land(store.path)
    assert len(orders) == 1 and positions == {"INFY": 8} and account["cash_paise"] == cash0


def test_kill_inside_protective_fill_keeps_rotation_open_then_recover_cancels(desk, monkeypatch):
    store, request = desk
    rotation.reserve(store, request)
    with monkeypatch.context() as mp:
        crash_on_audit(mp, "paper_order_filled")
        with pytest.raises(Crash):
            execute(store, "INFY", "SELL", 8, 244, protective=True)  # its cancel_pending rolls back with the fill
    with ClockStore(store.path).connect() as conn:
        assert conn.execute("SELECT status FROM paper_rotations").fetchone()[0] == "EXIT_RESERVED"
    _, _, orders, rotations, positions = land(store.path)
    assert [r["status"] for r in rotations] == ["CANCELLED"] and len(orders) == 1 and positions == {"INFY": 8}


def test_kill_inside_cancel_paths_is_atomic(desk, monkeypatch):
    store, request = desk
    created = rotation.reserve(store, request)
    with monkeypatch.context() as mp:
        crash_on_audit(mp, "paper_rotation_transition")
        with pytest.raises(Crash):
            rotation.abort(store, created["id"], "engine abort", None)
        with pytest.raises(Crash):
            recover(ClockStore(store.path), now=STAMP + 1)  # crash while recover() cancels the rotation
    with ClockStore(store.path).connect() as conn:  # nothing half-applied: rotation open, session still ACTIVE
        assert conn.execute("SELECT status FROM paper_rotations").fetchone()[0] == "EXIT_RESERVED"
        assert conn.execute("SELECT state FROM trading_sessions").fetchone()[0] == "ACTIVE"
    _, _, orders, rotations, _ = land(store.path)  # a second recover() converges
    assert [r["status"] for r in rotations] == ["CANCELLED"] and len(orders) == 1
    land(store.path)  # and is idempotent


@pytest.mark.parametrize("phase_two", [False, True])
def test_r4_unresolved_holds_reservations_blocks_checkpoint_and_new_sessions(approval, monkeypatch, phase_two):
    store, pending, candidate, row, identifier = approval
    if phase_two:
        with monkeypatch.context() as mp:
            crash_fill(mp, "BUY")
            with pytest.raises(DIED):
                rotation.run_rotation(store, None, pending, candidate, row, {}, 20_000)
        corrupt, held = "UPDATE paper_rotations SET proceeds=proceeds+1", "PROCEEDS_RESERVED"  # exit proceeds mismatch
    else:
        corrupt, held = "UPDATE positions SET quantity=2 WHERE symbol='INFY'", "EXIT_RESERVED"  # reserved 3 > held 2
    with ClockStore(store.path).connect() as conn:
        conn.execute(corrupt)
        reserved_before = conn.execute("SELECT reserved_paise FROM paper_rotations").fetchone()[0]
    fresh = ClockStore(store.path)
    with fresh.connect() as conn:
        assert reconcile(conn)["unresolved"] > 0
    recover(fresh, now=STAMP + 1)
    with fresh.connect() as conn:
        status, reserved = conn.execute("SELECT status,reserved_paise FROM paper_rotations").fetchone()
        checkpoint = conn.execute("SELECT state,detail FROM worker_checkpoints WHERE worker='recovery'").fetchone()
        assert (status, reserved) == (held, reserved_before)  # reservation held, no automatic release
        assert conn.execute("SELECT COUNT(*) FROM orders WHERE symbol='TCS' AND side='BUY'").fetchone()[0] == 0
        assert conn.execute("SELECT state FROM trading_sessions").fetchone()[0] == "INTERRUPTED"
    assert checkpoint["state"] == "BLOCKED" and json.loads(checkpoint["detail"])["unresolved"] > 0
    with pytest.raises(ValueError, match="reconciliation is blocked"):
        authorize(fresh, SessionSettings(mode="paper"), STAMP + 7200, now=STAMP + 2)
