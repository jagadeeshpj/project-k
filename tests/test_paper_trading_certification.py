"""Pass 6 deterministic paper-trading certification tests (Scenarios A–Z + simulated soak test).

Every test uses mock market feeds and controlled timestamps. Zero real broker calls are ever made.
"""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path
from time import time

import pytest

from backend import cash_equity_costs as costs
from backend import paper_execution as pe
from backend.core import Store, execute, snapshot, verify_audit_chain
from backend.engine import ROLES, Review, unanimous
from backend.lifecycle import IST, SessionSettings, authorize, day_key, paise, reconcile
from backend.real_broker import place_order
from backend.trading_mode import RealTradingLocked, readiness as trading_mode_status
from backend.upstox import MarketSettings, UpstoxMarket
from tests.gate_helpers import seed_pass


NOW = int(time())
TODAY_IST = datetime.fromtimestamp(NOW, IST).date()


def _mk_market(symbol="INFY", price=100.0, *, conn="CONNECTED", seg="NORMAL_OPEN", trade_time=None,
               volume=50_000, depth=None, upper=None, lower=None, avail=None, token_status=None, holiday=False):
    cur_now = int(time())
    if trade_time is None:
        trade_time = cur_now
    today_ist = datetime.fromtimestamp(cur_now, IST).date()
    m = UpstoxMarket()
    m.connection = conn
    m.segments = {"NSE_EQ": seg, "BSE_EQ": seg}
    if token_status:
        m.credential_metadata = {"token_status": token_status}
    if holiday:
        m.cash_calendar = (today_ist.year, {today_ist: {"NSE": False, "BSE": False}})
    if price is not None:
        key = f"NSE_EQ|INE009A01021" if symbol == "INFY" else f"NSE_EQ|INE{abs(hash(symbol)) % 10**9:09d}"
        m.quotes[symbol] = {
            "price": price,
            "change_pct": 1.0,
            "volume_ratio": 1.5,
            "trade_time": trade_time,
            "exchange_ltt": trade_time,
            "received_at": cur_now,
            "fetched_at": cur_now,
            "provider_at": cur_now,
            "depth": depth or (),
            "volume": volume,
            "segment": "NSE_EQ",
            "instrument_key": key,
            **({"upper_circuit": upper} if upper is not None else {}),
            **({"lower_circuit": lower} if lower is not None else {}),
            **({"available_qty": avail} if avail is not None else {}),
        }
    return m


def _setup_store(tmp_path, cash="10000.00"):
    s = Store(str(tmp_path / "paper_cert.db"))
    s.set_setting("cash", cash)
    seed_pass(s, "INFY")
    return s


def test_AB_buy_and_sell_weighted_avg_and_realized_pnl(tmp_path):
    now = int(time())
    store = _setup_store(tmp_path)
    mkt = _mk_market("INFY", price=100.0, trade_time=now)
    r1 = pe.submit_paper_order(store, mkt, pe.PaperOrderRequest(symbol="INFY", side="BUY", quantity=2, slippage_bps=5, request_id="buy-1"), now=now)
    assert r1["state"] == "FILLED" and r1["filled_quantity"] == 2
    assert r1["fills"][0]["price"] >= 100.0  # conservative BUY slippage
    # Second BUY at higher price checks weighted average cost
    mkt.quotes["INFY"]["price"] = 120.0
    r2 = pe.submit_paper_order(store, mkt, pe.PaperOrderRequest(symbol="INFY", side="BUY", quantity=2, slippage_bps=5, request_id="buy-2"), now=now)
    assert r2["state"] == "FILLED"
    pos = store.positions()[0]
    assert pos["quantity"] == 4 and 109.0 < pos["average_price"] < 112.0
    # Partial SELL
    mkt.quotes["INFY"]["price"] = 130.0
    s1 = pe.submit_paper_order(store, mkt, pe.PaperOrderRequest(symbol="INFY", side="SELL", quantity=2, slippage_bps=5, request_id="sell-1"), now=now)
    assert s1["state"] == "FILLED" and store.positions()[0]["quantity"] == 2
    # Full exit
    s2 = pe.submit_paper_order(store, mkt, pe.PaperOrderRequest(symbol="INFY", side="SELL", quantity=2, slippage_bps=5, request_id="sell-2"), now=now)
    assert s2["state"] == "FILLED" and store.positions() == []
    snap = snapshot(store, mkt.quote_snapshot()[0])
    assert snap["realized_net_paise"] > 0 and snap["total_fees_paise"] > 0


def test_CD_limit_order_waits_and_executes_within_limit(tmp_path):
    now = int(time())
    store = _setup_store(tmp_path)
    mkt = _mk_market("INFY", price=105.0, trade_time=now)
    o = pe.submit_paper_order(
        store, mkt,
        pe.PaperOrderRequest(symbol="INFY", side="BUY", order_type="LIMIT", quantity=2, limit_price=100.0, request_id="lim-buy-1"),
        now=now,
    )
    assert o["state"] == "PENDING" and o["reserved_paise"] > 0
    assert snapshot(store, {})["available_cash_paise"] < paise("10000.00")
    # Price still above limit -> remains PENDING
    mkt.quotes["INFY"]["price"] = 102.0
    assert pe.evaluate_pending_orders(store, mkt, now=now) == []
    # Price drops to limit -> fills at <= limit_price
    mkt.quotes["INFY"]["price"] = 99.5
    res = pe.evaluate_pending_orders(store, mkt, now=now)
    assert len(res) == 1 and res[0]["state"] == "FILLED"
    assert res[0]["fills"][0]["price"] <= 100.0
    assert store.positions()[0]["quantity"] == 2


def test_E_partial_fill_from_order_book_depth_then_complete(tmp_path):
    now = int(time())
    store = _setup_store(tmp_path)
    mkt = _mk_market("INFY", price=100.0, trade_time=now, depth=((99.9, 5, 100.0, 2), (99.8, 5, 100.1, 1)))
    o = pe.submit_paper_order(
        store, mkt,
        pe.PaperOrderRequest(symbol="INFY", side="BUY", order_type="LIMIT", quantity=5, limit_price=100.5, slippage_bps=0, request_id="pf-1"),
        now=now,
    )
    assert o["state"] == "PARTIALLY_FILLED" and o["filled_quantity"] == 3 and o["remaining_quantity"] == 2
    assert store.positions()[0]["quantity"] == 3
    # Second depth arrives for remaining 2 shares
    mkt.quotes["INFY"]["depth"] = ((99.9, 5, 100.2, 4),)
    upd = pe.evaluate_pending_orders(store, mkt, now=now)
    assert len(upd) == 1 and upd[0]["state"] == "FILLED" and upd[0]["filled_quantity"] == 5
    assert store.positions()[0]["quantity"] == 5 and len(upd[0]["fills"]) == 2


def test_FG_insufficient_cash_and_quantity_accounting_for_reservations(tmp_path):
    now = int(time())
    store = _setup_store(tmp_path, cash="500.00")
    mkt = _mk_market("INFY", price=110.0, trade_time=now)
    # Pending LIMIT BUY reserves ~400 -> second BUY for 200 fails
    pe.submit_paper_order(
        store, mkt,
        pe.PaperOrderRequest(symbol="INFY", side="BUY", order_type="LIMIT", quantity=4, limit_price=100.0, request_id="res-buy-1"),
        now=now,
    )
    with pytest.raises(ValueError, match="Insufficient paper cash"):
        pe.submit_paper_order(
            store, mkt,
            pe.PaperOrderRequest(symbol="INFY", side="BUY", quantity=2, request_id="res-buy-2"),
            now=now,
        )
    # Cancel releases cash
    pe.cancel_paper_order(store, "res-buy-1", now=now)
    mkt.quotes["INFY"]["price"] = 100.0
    pe.submit_paper_order(store, mkt, pe.PaperOrderRequest(symbol="INFY", side="BUY", quantity=2, request_id="ok-buy"), now=now)
    # Reserve 2 shares in pending SELL -> another SELL for 1 fails
    pe.submit_paper_order(
        store, mkt,
        pe.PaperOrderRequest(symbol="INFY", side="SELL", order_type="TARGET", quantity=2, trigger_price=150.0, request_id="res-sell-1"),
        now=now,
    )
    with pytest.raises(ValueError, match="available held quantity"):
        pe.submit_paper_order(store, mkt, pe.PaperOrderRequest(symbol="INFY", side="SELL", quantity=1, request_id="bad-sell"), now=now)


def test_HIJKL_quote_auth_session_holiday_circuit_rejections(tmp_path):
    now = int(time())
    store = _setup_store(tmp_path)
    # H: Stale quote (>60s)
    m_stale = _mk_market("INFY", price=100.0, trade_time=now - 120)
    with pytest.raises(ValueError, match="[Ss]tale"):
        pe.submit_paper_order(store, m_stale, pe.PaperOrderRequest(symbol="INFY", side="BUY", quantity=1, request_id="h-stale"), now=now)
    # I: Expired auth
    m_auth = _mk_market("INFY", price=100.0, conn="AUTH_FAILED", token_status="EXPIRED", trade_time=now)
    with pytest.raises(ValueError, match="authentication expired"):
        pe.submit_paper_order(store, m_auth, pe.PaperOrderRequest(symbol="INFY", side="BUY", quantity=1, request_id="i-auth"), now=now)
    # J: Market closed
    m_closed = _mk_market("INFY", price=100.0, seg="NORMAL_CLOSE", trade_time=now)
    with pytest.raises(ValueError, match="Market closed"):
        pe.submit_paper_order(store, m_closed, pe.PaperOrderRequest(symbol="INFY", side="BUY", quantity=1, request_id="j-closed"), now=now)
    # K: Market holiday
    m_hol = _mk_market("INFY", price=100.0, holiday=True, trade_time=now)
    with pytest.raises(ValueError, match="holiday"):
        pe.submit_paper_order(store, m_hol, pe.PaperOrderRequest(symbol="INFY", side="BUY", quantity=1, request_id="k-hol"), now=now)
    # L: Circuit limit (upper circuit BUY)
    m_circ = _mk_market("INFY", price=110.0, upper=110.0, trade_time=now)
    with pytest.raises(ValueError, match="Upper circuit"):
        pe.submit_paper_order(store, m_circ, pe.PaperOrderRequest(symbol="INFY", side="BUY", quantity=1, request_id="l-circ"), now=now)


def test_MNO_stop_target_and_gap_through_stop(tmp_path):
    now = int(time())
    store = _setup_store(tmp_path)
    mkt = _mk_market("INFY", price=100.0, trade_time=now)
    pe.submit_paper_order(store, mkt, pe.PaperOrderRequest(symbol="INFY", side="BUY", quantity=4, request_id="pos-1"), now=now)
    # M + O: Stop-loss at 95, price gaps straight down to 88 -> fills honestly at <= 88 (NOT fabricated at 95!)
    sl = pe.submit_paper_order(
        store, mkt,
        pe.PaperOrderRequest(symbol="INFY", side="SELL", order_type="STOP_LOSS", quantity=2, trigger_price=95.0, slippage_bps=5, request_id="sl-gap"),
        now=now,
    )
    assert sl["state"] == "PENDING"
    mkt.quotes["INFY"]["price"] = 88.0
    res_sl = pe.evaluate_pending_orders(store, mkt, now=now)
    assert len(res_sl) == 1 and res_sl[0]["state"] == "FILLED"
    assert res_sl[0]["fills"][0]["price"] < 88.0  # gap-through honesty!
    # N: Target at 110 -> triggers and fills when price reaches 111
    tgt = pe.submit_paper_order(
        store, mkt,
        pe.PaperOrderRequest(symbol="INFY", side="SELL", order_type="TARGET", quantity=2, trigger_price=110.0, slippage_bps=5, request_id="tgt-1"),
        now=now,
    )
    assert tgt["state"] == "PENDING"
    mkt.quotes["INFY"]["price"] = 111.0
    res_t = pe.evaluate_pending_orders(store, mkt, now=now)
    assert len(res_t) == 1 and res_t[0]["state"] == "FILLED"
    assert res_t[0]["fills"][0]["price"] > 109.0


def test_PQ_websocket_disconnect_and_reconnect(tmp_path):
    now = int(time())
    store = _setup_store(tmp_path)
    mkt = _mk_market("INFY", price=100.0, conn="DISCONNECTED", trade_time=now)
    with pytest.raises(ValueError, match="disconnected"):
        pe.submit_paper_order(store, mkt, pe.PaperOrderRequest(symbol="INFY", side="BUY", quantity=1, request_id="disc-1"), now=now)
    # Reconnect restores trading
    mkt.connection = "CONNECTED"
    ok = pe.submit_paper_order(store, mkt, pe.PaperOrderRequest(symbol="INFY", side="BUY", quantity=1, request_id="reconn-1"), now=now)
    assert ok["state"] == "FILLED"


def test_RST_idempotency_no_duplicate_fills_and_concurrency(tmp_path):
    now = int(time())
    store = _setup_store(tmp_path, cash="350.00")
    mkt = _mk_market("INFY", price=100.0, trade_time=now)
    # R: Duplicate request_id returns identical order, zero double-fill
    a = pe.submit_paper_order(store, mkt, pe.PaperOrderRequest(symbol="INFY", side="BUY", quantity=1, request_id="idem-1"), now=now)
    b = pe.submit_paper_order(store, mkt, pe.PaperOrderRequest(symbol="INFY", side="BUY", quantity=1, request_id="idem-1"), now=now)
    assert a["id"] == b["id"] and store.positions()[0]["quantity"] == 1
    # S: Re-evaluating pending orders never double-fills an already FILLED order
    assert pe.evaluate_pending_orders(store, mkt, now=now) == []
    assert store.positions()[0]["quantity"] == 1
    # T: Simultaneous concurrent BUY requests cannot overspend remaining ~250 cash
    def try_buy(i):
        try:
            return pe.submit_paper_order(store, mkt, pe.PaperOrderRequest(symbol="INFY", side="BUY", quantity=2, request_id=f"conc-{i}"), now=now)
        except ValueError:
            return None
    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = [x for x in pool.map(try_buy, range(4)) if x is not None]
    assert len(outcomes) == 1
    assert float(store.setting("cash")) >= 0.0


def test_UV_specialist_consensus_and_risk_guardian_rejection(tmp_path):
    now = int(time())
    good = Review(decision="APPROVE", evidence=["market"], rationale="ok", limitations="none", objections=[])
    reviews = {r: good for r in ROLES}
    assert unanimous(reviews) is True
    # U: 4/5 or objection blocks approval
    assert unanimous({**reviews, "News": good.model_copy(update={"decision": "HOLD"})}) is False
    assert unanimous({**reviews, "Critical Review": good.model_copy(update={"objections": ["unverified"]})}) is False
    # V: Risk Guardian rejects BUY exceeding per-trade cap / cash even with 5/5 approvals
    store = _setup_store(tmp_path, cash="5000.00")
    mkt = _mk_market("INFY", price=200.0, trade_time=now)
    with pytest.raises(ValueError, match="cap"):
        pe.submit_paper_order(store, mkt, pe.PaperOrderRequest(symbol="INFY", side="BUY", quantity=20, request_id="cap-rej"), now=now)


def test_WX_db_restart_expiry_and_full_ledger_reconciliation(tmp_path):
    now = int(time())
    db = str(tmp_path / "restart.db")
    store = Store(db)
    seed_pass(store, "INFY")
    mkt = _mk_market("INFY", price=100.0, trade_time=now)
    pe.submit_paper_order(store, mkt, pe.PaperOrderRequest(symbol="INFY", side="BUY", quantity=3, request_id="w-buy"), now=now)
    pe.submit_paper_order(
        store, mkt,
        pe.PaperOrderRequest(symbol="INFY", side="SELL", order_type="LIMIT", quantity=1, limit_price=150.0, ttl_seconds=10, request_id="w-exp"),
        now=now,
    )
    # W: Reopen DB simulating restart
    reopened = Store(db)
    assert reopened.positions()[0]["quantity"] == 3
    expired = pe.evaluate_pending_orders(reopened, mkt, now=now + 20)
    assert len(expired) == 1 and expired[0]["state"] == "EXPIRED"
    # X: Reconciliation & audit chain 100% clean
    with reopened.connect() as conn:
        assert reconcile(conn)["unresolved"] == 0
        assert verify_audit_chain(conn, reopened.checkpoint_dir)["ok"] is True


def test_Y_statutory_fee_and_tax_calculation():
    day = date(2026, 12, 21)
    intra_buy = costs.equity_charges(100_000, day=day, product="intraday", side="BUY", exchange="NSE")
    intra_sell = costs.equity_charges(100_000, day=day, product="intraday", side="SELL", exchange="NSE")
    deliv_sell = costs.equity_charges(100_000, day=day, product="delivery", side="SELL", exchange="NSE", dp_due=True)
    assert intra_buy.stt == 0 and intra_sell.stt > 0
    assert intra_buy.stamp > 0 and intra_sell.stamp == 0
    assert deliv_sell.dp == 2000 and deliv_sell.gst > 0
    assert intra_buy.total == sum(v for v in intra_buy.__dict__.values())


def test_Z_no_real_broker_order_submission_anywhere(tmp_path):
    with pytest.raises(RealTradingLocked):
        place_order("INFY", "BUY", 1, 100.0)
    store = Store(str(tmp_path / "safe.db"))
    with store.connect() as conn:
        st = trading_mode_status(conn)
        assert st["effective_mode"] == "PAPER" and st["real_locked"] is True
    # Confirm Upstox transport only issues HTTP GET
    up_src = Path("backend/upstox.py").read_text(encoding="utf-8")
    assert 'client.stream("GET"' in up_src
    assert not re.search(r'client\.(post|put|delete|patch)\(', up_src, re.I)


def test_deterministic_simulated_soak_lifecycle(tmp_path):
    """Deterministic simulation (NOT a live-market soak test): multi-tick lifecycle + disconnect + reconnect + restart."""
    db = str(tmp_path / "soak_sim.db")
    store = Store(db)
    seed_pass(store, "INFY")
    t = int(time()) - 20
    mkt = _mk_market("INFY", price=100.0, trade_time=t, depth=((99.9, 10, 100.0, 2),))
    mkt.quotes["INFY"]["received_at"] = t
    # Tick 1: partial BUY (2/4)
    o = pe.submit_paper_order(store, mkt, pe.PaperOrderRequest(symbol="INFY", side="BUY", order_type="LIMIT", quantity=4, limit_price=100.5, slippage_bps=0, request_id="soak-1"), now=t)
    assert o["state"] == "PARTIALLY_FILLED"
    # Tick 2: disconnect (must not fill)
    t += 5; mkt.connection = "DISCONNECTED"
    assert pe.evaluate_pending_orders(store, mkt, now=t) == []
    # Tick 3: reconnect & complete remaining 2 shares
    t += 5; mkt.connection = "CONNECTED"; mkt.quotes["INFY"].update(trade_time=t, received_at=t, depth=((99.9, 10, 100.1, 5),))
    upd = pe.evaluate_pending_orders(store, mkt, now=t)
    assert upd and upd[0]["state"] == "FILLED"
    # Tick 4: place target SELL at 105, then hit target
    pe.submit_paper_order(store, mkt, pe.PaperOrderRequest(symbol="INFY", side="SELL", order_type="TARGET", quantity=4, trigger_price=105.0, request_id="soak-exit"), now=t)
    t += 10; mkt.quotes["INFY"].update(price=106.0, trade_time=t, received_at=t, depth=())
    ex = pe.evaluate_pending_orders(store, mkt, now=t)
    assert ex and ex[0]["state"] == "FILLED"
    # Restart & reconcile
    reopened = Store(db)
    assert reopened.positions() == []
    with reopened.connect() as conn:
        assert reconcile(conn)["unresolved"] == 0
        assert verify_audit_chain(conn, reopened.checkpoint_dir)["ok"] is True


def test_pass7_partial_fill_with_stop_target_vwap_and_protection_timing(tmp_path):
    """Partial-fill BUY with stop_price+target_price completes across 2 slices, computes exact VWAP, and attaches protection once filled."""
    now = int(time())
    store = _setup_store(tmp_path, cash="5000.00")
    # Slice 1: 2 @ 100.00 + 1 @ 100.10 -> 3 shares, VWAP = round((20000 + 10010) / 3) = 10003 paise
    mkt = _mk_market("INFY", price=100.0, trade_time=now, depth=((99.9, 5, 100.0, 2), (99.8, 5, 100.1, 1)))
    o = pe.submit_paper_order(
        store, mkt,
        pe.PaperOrderRequest(
            symbol="INFY", side="BUY", order_type="LIMIT", quantity=5,
            limit_price=101.0, slippage_bps=0, stop_price=95.0, target_price=112.0,
            request_id="p7-pf-prot",
        ),
        now=now,
    )
    assert o["state"] == "PARTIALLY_FILLED" and o["filled_quantity"] == 3 and o["remaining_quantity"] == 2
    assert o["average_fill_price_paise"] == 10003
    with store.connect() as conn:
        assert conn.execute("SELECT 1 FROM managed_positions WHERE symbol='INFY'").fetchone() is None
    # Slice 2: 2 @ 100.40 -> total 5 shares, VWAP = round((3*10003 + 2*10040) / 5) = round(50089 / 5) = 10018 paise
    mkt.quotes["INFY"]["depth"] = ((99.9, 5, 100.4, 4),)
    upd = pe.evaluate_pending_orders(store, mkt, now=now)
    assert len(upd) == 1 and upd[0]["state"] == "FILLED" and upd[0]["filled_quantity"] == 5
    assert upd[0]["reserved_paise"] == 0
    assert upd[0]["average_fill_price_paise"] == 10018
    assert upd[0]["average_fill_price"] == 100.18
    with store.connect() as conn:
        mp = conn.execute("SELECT stop, target FROM managed_positions WHERE symbol='INFY'").fetchone()
        assert mp is not None and mp["stop"] == 95.0 and mp["target"] == 112.0
        assert reconcile(conn)["unresolved"] == 0
        assert reconcile(conn)["reserved_cash_paise"] == 0


def test_pass7_reservation_no_double_counting_and_reconcile_parity(tmp_path):
    """Two pending BUY orders reserve cash accurately; filling Order 1 uses its own reservation without stealing Order 2's."""
    now = int(time())
    store = _setup_store(tmp_path, cash="500.00")
    seed_pass(store, "HDFCBANK")
    mkt = _mk_market("INFY", price=110.0, trade_time=now)
    mkt.quotes["HDFCBANK"] = {
        "price": 110.0, "change_pct": 0.5, "volume_ratio": 1.2,
        "trade_time": now, "exchange_ltt": now, "received_at": now,
        "fetched_at": now, "provider_at": now, "depth": (),
        "volume": 50_000, "segment": "NSE_EQ", "instrument_key": "NSE_EQ|INE040A01034",
    }
    o1 = pe.submit_paper_order(
        store, mkt,
        pe.PaperOrderRequest(symbol="INFY", side="BUY", order_type="LIMIT", quantity=2, limit_price=100.0, slippage_bps=0, request_id="p7-r1"),
        now=now,
    )
    o2 = pe.submit_paper_order(
        store, mkt,
        pe.PaperOrderRequest(symbol="HDFCBANK", side="BUY", order_type="LIMIT", quantity=2, limit_price=100.0, slippage_bps=0, request_id="p7-r2"),
        now=now,
    )
    with store.connect() as conn:
        rec = reconcile(conn)
        pend = pe.pending_reserved_paise(conn)
        assert rec["reserved_cash_paise"] == pend == o1["reserved_paise"] + o2["reserved_paise"]
        assert rec["unresolved"] == 0
    # Third BUY exceeding remaining ~100 cash must be rejected
    with pytest.raises(ValueError, match="Insufficient paper cash"):
        pe.submit_paper_order(
            store, mkt,
            pe.PaperOrderRequest(symbol="INFY", side="BUY", quantity=1, slippage_bps=0, request_id="p7-r3"),
            now=now,
        )
    # Order 1 becomes executable; must fill cleanly using its own reservation without double-counting
    mkt.quotes["INFY"]["price"] = 100.0
    upd = pe.evaluate_pending_orders(store, mkt, now=now)
    assert len(upd) == 1 and upd[0]["id"] == "p7-r1" and upd[0]["state"] == "FILLED"
    with store.connect() as conn:
        rec = reconcile(conn)
        assert rec["reserved_cash_paise"] == o2["reserved_paise"]
        assert rec["unresolved"] == 0
    # Cancel Order 2 -> reservation drops to 0
    c2 = pe.cancel_paper_order(store, "p7-r2", now=now)
    assert c2["state"] == "CANCELLED" and c2["reserved_paise"] == 0
    with store.connect() as conn:
        rec = reconcile(conn)
        assert rec["reserved_cash_paise"] == 0 and rec["unresolved"] == 0


def test_pass7_partial_fill_cancel_attaches_protection(tmp_path):
    """Cancelling a PARTIALLY_FILLED BUY with stop/target releases reservation and protects already-filled shares."""
    now = int(time())
    store = _setup_store(tmp_path, cash="5000.00")
    mkt = _mk_market("INFY", price=100.0, trade_time=now, depth=((99.9, 5, 100.0, 2),))
    o = pe.submit_paper_order(
        store, mkt,
        pe.PaperOrderRequest(
            symbol="INFY", side="BUY", order_type="LIMIT", quantity=5,
            limit_price=101.0, slippage_bps=0, stop_price=94.0, target_price=110.0,
            request_id="p7-pf-cancel",
        ),
        now=now,
    )
    assert o["state"] == "PARTIALLY_FILLED" and o["filled_quantity"] == 2
    cancelled = pe.cancel_paper_order(store, "p7-pf-cancel", now=now)
    assert cancelled["state"] == "CANCELLED" and cancelled["reserved_paise"] == 0
    with store.connect() as conn:
        mp = conn.execute("SELECT stop, target FROM managed_positions WHERE symbol='INFY'").fetchone()
        assert mp is not None and mp["stop"] == 94.0 and mp["target"] == 110.0
        assert reconcile(conn)["unresolved"] == 0
        assert reconcile(conn)["reserved_cash_paise"] == 0


def test_pro_trader_preview_risk_reward_sizing_and_microstructure(tmp_path):
    """preview_paper_order() returns integer-paise risk_reward, position_sizing, and depth microstructure."""
    now = int(time())
    store = _setup_store(tmp_path, cash="5000.00")
    mkt = _mk_market(
        "INFY", price=100.0, trade_time=now, volume=123456,
        upper=110.0, lower=90.0,
        depth=((99.9, 100, 100.1, 50), (99.8, 200, 100.2, 75)),
    )
    res = pe.preview_paper_order(
        store, mkt,
        pe.PaperOrderRequest(
            symbol="INFY", side="BUY", order_type="LIMIT", quantity=10,
            limit_price=100.0, slippage_bps=0, stop_price=95.0, target_price=110.0,
        ),
        now=now,
    )
    rr = res["risk_reward"]
    assert rr is not None
    assert rr["rr_ratio"] == 2.0  # (110-100) / (100-95)
    assert rr["breakeven_price"] > 100.0  # accounts for round-trip charges
    assert rr["max_loss_paise"] == 5000 + rr["round_trip_fees_paise"]
    assert rr["potential_profit_paise"] == max(0, 10000 - rr["round_trip_fees_paise"])
    ps = res["position_sizing"]
    assert ps["max_affordable_qty"] >= 10
    assert ps["suggested_qty_1pct_risk"] is not None and ps["suggested_qty_1pct_risk"] >= 1
    micro = res["market_microstructure"]
    assert micro["volume"] == 123456
    assert micro["upper_circuit"] == 110.0 and micro["lower_circuit"] == 90.0
    assert micro["bid_top"] == 99.9 and micro["ask_top"] == 100.1
    assert len(micro["depth_levels"]) == 2
    assert micro["spread_bps"] is not None and micro["spread_bps"] > 0


def test_pro_trader_quote_endpoint_and_guardian_trade_stats(tmp_path):
    """GET /api/paper-orders/quote/{symbol} and GET /api/guardian/positions return pro-trader telemetry safely."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.guardian_routes import guardian_router

    now = int(time())
    store = _setup_store(tmp_path, cash="5000.00")
    mkt = _mk_market(
        "INFY", price=100.0, trade_time=now, volume=5000,
        depth=((99.9, 10, 100.1, 12),),
    )
    # Seed a BUY with stop/target and one closed profitable SELL
    pe.submit_paper_order(
        store, mkt,
        pe.PaperOrderRequest(symbol="INFY", side="BUY", quantity=4, slippage_bps=0, stop_price=95.0, target_price=112.0, request_id="pt-b1"),
        now=now,
    )
    mkt.quotes["INFY"]["price"] = 120.0
    mkt.quotes["INFY"]["depth"] = ((120.0, 10, 120.2, 12),)
    pe.submit_paper_order(
        store, mkt,
        pe.PaperOrderRequest(symbol="INFY", side="SELL", quantity=2, slippage_bps=0, request_id="pt-s1"),
        now=now,
    )

    test_app = FastAPI()
    test_app.include_router(pe.paper_orders_router(lambda: store, mkt, lambda: False))
    test_app.include_router(guardian_router(lambda: store, mkt))
    client = TestClient(test_app, base_url="http://127.0.0.1:8000")

    q = client.get("/api/paper-orders/quote/INFY")
    assert q.status_code == 200
    qd = q.json()
    assert qd["symbol"] == "INFY" and qd["held_quantity"] == 2
    assert qd["real_broker_order_available"] is False
    assert qd["microstructure"]["depth_levels"][0]["bid_price"] == 120.0

    g = client.get("/api/guardian/positions")
    assert g.status_code == 200
    gd = g.json()
    ts = gd["trade_stats"]
    assert ts["closed_today"] == 1 and ts["wins_today"] == 1 and ts["win_rate_pct"] == 100.0
    assert ts["capital_utilization_pct"] > 0
    pos = gd["positions"][0]
    assert pos["risk_reward"] is not None
    assert pos["risk_reward"]["r_multiple_current"] is not None
    assert pos["risk_reward"]["stop_distance_pct"] > 0
