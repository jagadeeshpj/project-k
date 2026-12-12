"""Rotation buys and pending reserved cash count against the intraday strategy (a rotation's capital sleeve is its horizon)."""
import pytest

from backend import rotation, strategy_book
from backend.core import execute
from backend.strategy_book import Strategy
from tests.test_rotation import STAMP, approval, desk  # noqa: F401  (fixtures)


def tighten(store, **changes):
    strategy_book.authorize(store, "intraday", **changes)


def run(approval):
    store, pending, candidate, row, _ = approval
    return rotation.run_rotation(store, None, pending, candidate, row, {}, 20_000)


def test_unauthorized_strategy_refuses_reservation(desk):
    store, request = desk
    book = strategy_book.load(store.connect())
    book.strategies["intraday"] = Strategy()
    strategy_book.save(store, book)
    with pytest.raises(ValueError, match="not authorized"):
        rotation.reserve(store, request)
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM paper_rotations").fetchone()[0] == 0


def test_position_limit_refuses_reservation(desk):
    store, request = desk
    with store.connect() as conn:
        conn.execute("INSERT INTO paper_position_strategy VALUES ('INFY','intraday',?)", (STAMP,))
    tighten(store, max_positions=1)
    # INFY is fully kept (3 of 8 rotated), so the slot stays taken
    with pytest.raises(ValueError, match="position limit"):
        rotation.reserve(store, request)


def test_completed_rotation_is_tracked_in_strategy(approval):
    store = approval[0]
    fill = run(approval)
    with store.connect() as conn:
        assert conn.execute("SELECT horizon FROM paper_position_strategy WHERE symbol='TCS'").fetchone()[0] == "intraday"
        cost = conn.execute("SELECT cost_paise FROM positions WHERE symbol='TCS'").fetchone()[0]
        assert strategy_book.capital_room(conn, "intraday") == 10000 * 100 - cost
    assert fill["status"] == "FILLED"


def test_capital_exceeded_refuses_before_selling(approval):
    store = approval[0]
    tighten(store, capital_rupees=1)
    with pytest.raises(ValueError, match="capital allocation"):
        run(approval)
    assert len(store.orders()) == 1  # only the original INFY buy: nothing sold


def test_trade_risk_exceeded_refuses_before_selling(approval):
    store = approval[0]
    tighten(store, max_trade_risk_rupees=1)
    with pytest.raises(ValueError, match="risk limit"):
        run(approval)
    assert len(store.orders()) == 1


def test_pending_reserved_cash_counts_until_released(approval, monkeypatch):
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
        reserved = conn.execute("SELECT reserved_paise FROM paper_rotations WHERE id=?", (identifier,)).fetchone()[0]
        assert reserved > 0
        assert strategy_book.capital_room(conn, "intraday") == 10000 * 100 - reserved
        assert strategy_book.capital_room(conn, "intraday", except_rotation=identifier) == 10000 * 100
        with pytest.raises(ValueError, match="capital allocation"):
            strategy_book.guard(conn, "intraday", 10000 * 100 - reserved + 1)
        strategy_book.guard(conn, "intraday", 10000 * 100, except_rotation=identifier)


def test_protective_exit_never_blocked_by_strategy(desk):
    store, request = desk
    rotation.reserve(store, request)
    book = strategy_book.load(store.connect())
    book.strategies["intraday"] = Strategy()  # authorization revoked mid-rotation
    strategy_book.save(store, book)
    assert execute(store, "INFY", "SELL", 8, 244, protective=True)["status"] == "FILLED"
