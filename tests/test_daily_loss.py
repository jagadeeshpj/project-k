from datetime import datetime, timedelta, timezone

import pytest

from backend import daily_loss, rotation
from backend.cash_equity_costs import EquityInstrument
from backend.core import Store, execute, utcnow
from backend.daily_loss import check_buy, daily_pnl, ist_day, record_breach
from backend.lifecycle import IST
from backend.real_risk import validate_real
from tests.gate_helpers import seed_pass
from tests.test_rotation import STAMP, approval, desk  # noqa: F401 (fixtures)

DAY1 = int(datetime(2026, 12, 10, 11, 0, tzinfo=IST).timestamp())
DAY2 = DAY1 + 86400


class Clock(Store):
    now = DAY2

    def connect(self):
        conn = super().connect()
        conn.create_function("unixepoch", -1, lambda *_: type(self).now)
        return conn


REAL_MARKS = daily_loss.marks_for_holdings


@pytest.fixture(autouse=True)
def real_marks(monkeypatch):  # opt out of the conftest flat-mark double; no market feed unless a test sets one
    monkeypatch.setattr(daily_loss, "marks_for_holdings", REAL_MARKS)
    monkeypatch.setattr(daily_loss, "mark_source", None)


def feed(monkeypatch, **prices):
    monkeypatch.setattr(daily_loss, "mark_source", lambda symbols: {s: prices[s] for s in symbols if s in prices})


@pytest.fixture
def store(tmp_path):
    Clock.now = DAY2
    return Clock(str(tmp_path / "dl.db"))


def order(c, symbol, side, qty, price, fee, day, realized=None):
    realized = -fee if realized is None else realized
    c.execute("""INSERT INTO orders(symbol,side,quantity,price,fee,status,created_at,price_paise,fee_paise,realized_paise,trading_day)
                 VALUES (?,?,?,?,?,'FILLED','t',?,?,?,?)""", (symbol, side, qty, price / 100, fee / 100, price, fee, realized, day))


def position(c, symbol, qty, cost):
    c.execute("INSERT OR REPLACE INTO positions(symbol,quantity,average_price,updated_at,cost_paise) VALUES (?,?,?,?,?)",
              (symbol, qty, cost / qty / 100, "t", cost))


def prev_close(c, key, day, close):
    stamp = int(datetime.fromisoformat(day).replace(tzinfo=IST).timestamp())
    c.execute("INSERT INTO candle_cache_bars VALUES (?,?,?,?,?,?,?,?,?)", (key, "1d", stamp, day, close, close, close, close, 1))


def test_ist_day_boundary_differs_from_utc():
    before = datetime(2026, 12, 11, 23, 59, tzinfo=IST)
    midnight = datetime(2026, 12, 12, 0, 0, tzinfo=IST)
    assert midnight.astimezone(timezone.utc).date().isoformat() == "2026-12-11"  # UTC still says the 11th
    assert ist_day(before) == ist_day(int(before.timestamp())) == "2026-12-11"
    assert ist_day(midnight) == ist_day(midnight.astimezone(timezone.utc).isoformat()) == "2026-12-12"
    assert ist_day("2026-12-11T18:30:00") == "2026-12-12"  # naive = UTC


def test_overnight_measured_from_previous_close_and_fallback_is_flagged(store):
    with store.connect() as c:
        position(c, "INFY", 10, 100_000)  # bought at 100.00 on an earlier day
        assert daily_pnl(c, "paper", DAY2, {"INFY": 10_500})["components"][0]["flags"] == ["prev_close_unavailable"]
        assert daily_pnl(c, "paper", DAY2, {"INFY": 10_500})["unrealized"] == 5_000  # vs entry, flagged
        prev_close(c, "INFY", "2026-12-10", 110.0)
        pnl = daily_pnl(c, "paper", DAY2, {"INFY": 10_500})
    assert (pnl["realized"], pnl["unrealized"], pnl["charges"], pnl["total"]) == (0, -5_000, 0, -5_000)
    assert pnl["components"][0]["basis_source"] == "prev_close" and not pnl["components"][0]["flags"]


def test_intraday_measured_from_entry_including_charges(store):
    with store.connect() as c:
        order(c, "TCS", "BUY", 10, 10_000, 20, "2026-12-11")
        position(c, "TCS", 10, 100_000)
        pnl = daily_pnl(c, "paper", DAY2, {"TCS": 9_900})
    assert (pnl["realized"], pnl["unrealized"], pnl["charges"], pnl["total"]) == (0, -1_000, 20, -1_020)


def test_partial_close_of_overnight_position_is_not_double_counted(store):
    with store.connect() as c:
        prev_close(c, "INFY", "2026-12-10", 110.0)
        order(c, "INFY", "SELL", 4, 10_800, 10, "2026-12-11", realized=4 * 10_800 - 40_000 - 10)
        position(c, "INFY", 6, 60_000)
        pnl = daily_pnl(c, "paper", DAY2, {"INFY": 10_700})
    assert (pnl["realized"], pnl["unrealized"], pnl["charges"]) == (-800, -1_800, 10)
    assert pnl["total"] == (6 * 10_700 + 4 * 10_800 - 10) - 10 * 11_000  # end value - start value


def test_breach_blocks_manual_buy_persists_after_recovery_and_restart_then_clears(store, tmp_path):
    seed_pass(store, "INFY")
    execute(store, "INFY", "BUY", 1, 2000)
    execute(store, "INFY", "SELL", 1, 1600)  # -400 + charges > default 300 limit: breach stored on the sell
    with store.connect() as c:
        assert daily_loss.breached(c, "paper", "2026-12-11")
        order(c, "WIN", "SELL", 1, 100_000, 0, "2026-12-11", realized=100_000)  # P&L recovers
        assert daily_pnl(c, "paper", DAY2)["total"] > 0
    seed_pass(store, "TCS")
    with pytest.raises(ValueError, match="daily loss limit"):
        execute(store, "TCS", "BUY", 1, 100)
    with pytest.raises(ValueError, match="daily loss limit"):
        execute(Clock(store.path), "TCS", "BUY", 1, 100)  # restart
    Clock.now = DAY2 + 86400
    seed_pass(store, "TCS")
    assert execute(Clock(store.path), "TCS", "BUY", 1, 100)["status"] == "FILLED"


def test_blocked_buy_records_breach_even_though_order_transaction_rolls_back(store, monkeypatch):
    feed(monkeypatch, X=100)  # X priced flat at cost: the breach comes from today's charges, not a missing mark
    with store.connect() as c:
        order(c, "X", "BUY", 1, 100, 40_000, "2026-12-11")  # Rs 400 of charges today
        position(c, "X", 1, 100)
    seed_pass(store, "INFY")
    with pytest.raises(daily_loss.DailyLossBlocked):
        execute(store, "INFY", "BUY", 1, 100)
    with store.connect() as c:
        assert daily_loss.breached(c, "paper", "2026-12-11")


def test_autonomous_buy_blocked_and_protective_exit_allowed(desk):  # noqa: F811
    store, _ = desk
    with store.connect() as c:
        record_breach(c, "paper", ist_day(STAMP), {})
        session = c.execute("SELECT id FROM trading_sessions").fetchone()[0]
    seed_pass(store, "TCS", "auto-tcs")
    with pytest.raises(ValueError, match="daily loss limit"):
        execute(store, "TCS", "BUY", 3, 75, "auto-tcs", issuer="INE000TEST01", managed=(70, 90), session_id=session,
                instrument=EquityInstrument(exchange="NSE", isin="INE467B01029"))
    assert execute(store, "INFY", "SELL", 8, 244, protective=True)["status"] == "FILLED"


def test_rotation_purchase_blocked_before_any_sale(approval):  # noqa: F811
    store, pending, candidate, row, _ = approval
    with store.connect() as c:
        record_breach(c, "paper", ist_day(STAMP), {})
    with pytest.raises(ValueError, match="daily loss limit"):
        rotation.run_rotation(store, None, pending, candidate, row, {}, 20_000)
    with store.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM orders WHERE side='SELL'").fetchone()[0] == 0


def test_paper_and_real_are_independent(store):
    now = datetime.now(timezone.utc)
    with store.connect() as c:
        c.execute("INSERT INTO real_cash_events(kind,amount_paise,created_at) VALUES ('DEPOSIT',?,?)", (1_000_000_00, utcnow()))
        for side, price in (("BUY", 1000_00), ("SELL", 700_00)):
            oid = c.execute("""INSERT INTO real_orders(symbol,side,quantity,price_paise,status,created_at)
                               VALUES ('RIL',?,10,?,'FILLED',?)""", (side, price, utcnow())).lastrowid
            c.execute("""INSERT INTO real_fills(real_order_id,quantity,price_paise,fee_paise,filled_at,created_at)
                         VALUES (?,10,?,100,?,?)""", (oid, price, utcnow(), utcnow()))
        real = check_buy(c, "real", now.timestamp())
        assert not real["ok"] and real["pnl"]["total"] == -3_000_00 - 200
        assert check_buy(c, "paper", now.timestamp())["ok"]
        assert any("daily loss" in r.lower() for r in validate_real(c, "INFY", "BUY", 1, 100_00)["reasons"])
        assert daily_loss.breached(c, "real", ist_day(now)) and not daily_loss.breached(c, "paper", ist_day(now))
        record_breach(c, "paper", ist_day(DAY2), {})
        c.execute("DELETE FROM settings WHERE key LIKE 'daily_loss_breach:real:%'")
        c.execute("DELETE FROM real_fills")
        assert check_buy(c, "real", now.timestamp())["ok"]



def overnight_infy(c, qty=100, cost=10_000, close=100.0, day="2026-12-10"):
    position(c, "INFY", qty, qty * cost)
    prev_close(c, "INFY", day, close)


def test_unrealized_loss_on_other_holding_blocks_buy_and_records_breach(store, monkeypatch):
    with store.connect() as c:
        overnight_infy(c)
    feed(monkeypatch, INFY=9_400)  # -6/share x 100 = -600 vs the 300 limit
    seed_pass(store, "TCS")
    with pytest.raises(ValueError, match="daily loss limit reached"):
        execute(store, "TCS", "BUY", 1, 100)
    with store.connect() as c:
        assert daily_loss.breached(c, "paper", "2026-12-11")


def test_unpriced_holding_fails_closed_without_recording_a_breach(store):
    with store.connect() as c:
        overnight_infy(c)
    seed_pass(store, "TCS")
    with pytest.raises(ValueError, match="Price unavailable for held INFY"):
        execute(store, "TCS", "BUY", 1, 100)
    with store.connect() as c:
        assert not daily_loss.breached(c, "paper", "2026-12-11")
        c.execute("INSERT INTO candle_cache_bars VALUES ('INFY','1minute',1,'2026-12-11',99,99,99,99.5,1)")  # today's bar
        assert check_buy(c, "paper", DAY2)["pnl"]["components"][0]["mark_paise"] == 9_950


def test_stale_previous_close_falls_back_to_entry(store):
    with store.connect() as c:
        overnight_infy(c, day="2026-12-01")  # 10 days old: not the previous trading day
        part = daily_pnl(c, "paper", DAY2, {"INFY": 10_000})["components"][0]
        assert (part["basis_source"], part["flags"]) == ("entry_fallback", ["prev_close_unavailable"])
        prev_close(c, "INFY", "2026-12-06", 101.0)  # within the weekend/holiday window
        assert daily_pnl(c, "paper", DAY2, {"INFY": 10_000})["components"][0]["basis_paise"] == 10_100


def test_same_day_rebuy_fallback_uses_overnight_average(store):
    with store.connect() as c:
        order(c, "INFY", "BUY", 5, 12_000, 0, "2026-12-11")
        position(c, "INFY", 15, 10 * 10_000 + 5 * 12_000)
        part = daily_pnl(c, "paper", DAY2, {"INFY": 12_000})["components"][0]
    assert part["basis_paise"] == 10_000 and part["unrealized_paise"] == 10 * 2_000


def real_holding(c, symbol, qty, avg, detail="{}"):
    c.execute("INSERT INTO real_positions(symbol,quantity,average_price_paise,updated_at) VALUES (?,?,?,?)", (symbol, qty, avg, utcnow()))
    c.execute("INSERT INTO real_orders(symbol,side,quantity,price_paise,status,detail,created_at) VALUES (?,'BUY',?,?,'FILLED',?,?)",
              (symbol, qty, avg, detail, "2026-12-01T05:00:00+00:00"))


def test_real_prev_close_found_from_instrument_exchange_and_isin(store):
    with store.connect() as c:
        real_holding(c, "RIL", 10, 1000_00, '{"exchange": "NSE", "isin": "INE002A01018"}')
        prev_close(c, "NSE_EQ|INE002A01018", "2026-12-10", 1100.0)
        part = daily_pnl(c, "real", DAY2, {"RIL": 1050_00})["components"][0]
    assert part["basis_source"] == "prev_close" and part["unrealized_paise"] == 10 * -50_00



def test_loss_on_priced_holding_with_unpriced_other_holding_never_records_a_breach(store, monkeypatch):
    # INFY -350 vs the 300 limit, but TCS (unpriced) may hide a gain: block the BUY, never persist a breach
    with store.connect() as c:
        overnight_infy(c)
        position(c, "TCS", 10, 10 * 10_000)
        prev_close(c, "TCS", "2026-12-10", 100.0)
    feed(monkeypatch, INFY=9_650)
    with store.connect() as c:
        verdict = check_buy(c, "paper", DAY2, record=True)
        assert not verdict["ok"] and "Price unavailable for held TCS" in verdict["reason"]
        assert verdict["breach"] is False
        assert not daily_loss.breached(c, "paper", "2026-12-11")


def test_same_day_buy_before_first_sell_recovers_overnight_basis(store):
    # 10 overnight @100; today BUY 10 @120 (avg 110), then SELL 5 @110 -> realized vs blended 110 = -fee only.
    # Without a prev close, overnight shares must fall back to their overnight 100, not the blended 110.
    with store.connect() as c:
        order(c, "INFY", "BUY", 10, 12_000, 20, "2026-12-11", realized=-20)
        order(c, "INFY", "SELL", 5, 11_000, 10, "2026-12-11", realized=5 * 11_000 - 5 * 11_000 - 10)
        position(c, "INFY", 15, 15 * 11_000)
        pnl = daily_pnl(c, "paper", DAY2, {"INFY": 11_000})
    comp = pnl["components"][0]
    assert comp["basis_source"] == "entry_fallback" and comp["basis_paise"] == 10_000
