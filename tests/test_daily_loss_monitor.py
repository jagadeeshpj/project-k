"""I5: an unrealized-only breach seen by the engine tick persists for the IST day. I6: sizing headroom uses daily P&L."""
import pytest

from backend import daily_loss
from backend.core import execute, size_managed_buy
from backend.engine import Engine
from backend.lifecycle import SessionSettings
from tests.gate_helpers import seed_pass
from tests.test_daily_loss import DAY2, Clock, position, store  # noqa: F401 (fixture)

DAY = "2026-12-11"


def live(**prices):
    return {s: {"price": p, "source": "LIVE"} for s, p in prices.items()}


def test_dip_past_limit_then_recovery_still_blocks_buy_after_restart(store):
    with store.connect() as c:
        position(c, "X", 10, 100_000)  # held overnight at Rs 100, no prev close: basis = entry
    Engine.monitor_daily_loss(store, live(X=60), DAY2)  # t1: -Rs 400 unrealized > default Rs 300 limit
    Engine.monitor_daily_loss(store, live(X=101), DAY2 + 60)  # t2: recovered
    seed_pass(store, "TCS")
    with pytest.raises(ValueError, match="daily loss limit was reached"):
        execute(Clock(store.path), "TCS", "BUY", 1, 100)  # t3, new Store


def test_incomplete_or_non_live_marks_never_record_and_errors_do_not_raise(store):
    with store.connect() as c:
        position(c, "X", 10, 100_000)
        position(c, "Y", 10, 100_000)
    Engine.monitor_daily_loss(store, live(X=10), DAY2)  # Y unmarked
    Engine.monitor_daily_loss(store, {"X": {"price": 10, "source": "REST"}, **live(Y=10)}, DAY2)
    with store.connect() as c:
        assert not daily_loss.breached(c, "paper", DAY)
    Engine.monitor_daily_loss(store, {"X": {"source": "LIVE"}, **live(Y=10)}, DAY2)  # malformed tick: logged, no raise
    Engine.monitor_daily_loss(store, live(X=10, Y=10), DAY2)
    with store.connect() as c:
        assert daily_loss.breached(c, "paper", DAY)


def size(store, marks):
    config = SessionSettings(mode="paper", capital_rupees=10_000, max_daily_loss_rupees=300, max_position_risk_rupees=250)
    with store.connect() as c:
        return size_managed_buy(c, {"trading_day": DAY}, config, 10_000, 9_000, 10_000_000, None, DAY, marks=marks)["quantity"]


def test_sizing_headroom_includes_unrealized_loss(store):
    with store.connect() as c:
        position(c, "X", 10, 100_000)
    flat = size(store, None)
    quantity = size(store, {"X": 7_800})  # -Rs 220 open: Rs 80 headroom left
    assert quantity < flat and quantity * 1_000 <= 8_000
    with pytest.raises(ValueError, match="One share exceeds"):
        size(store, {"X": 7_000})  # headroom exhausted: size 0
