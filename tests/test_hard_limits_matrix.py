"""MR-31 / S2: every BUY entry path x every hard limit is blocked with a reason, and an AI approval never clears a limit.

Paths: manual BUY, autonomous engine entry (managed paper BUY with a strategy), rotation BUY (replacement leg).
Every cell builds a world where all five specialists have already approved, applies exactly one limit, and attempts the
entry. The `None` control cell proves the same attempt fills, so a block can only come from the limit under test."""
from datetime import datetime
from decimal import Decimal
import json
import re
from uuid import uuid4

import pytest

from backend import daily_loss, news_risk, rotation, strategy_book
from backend.cash_equity_costs import EquityInstrument
from backend.core import Store, execute
from backend.engine import ROLES
from backend.investor_gate import evaluate_gate
from backend.lifecycle import IST, SessionSettings, active_session, authorize, claim, enqueue
from tests.gate_helpers import seed_pass

STAMP = int(datetime(2026, 12, 7, 10, 15, tzinfo=IST).timestamp())
SOURCE = EquityInstrument(exchange="NSE", isin="INE009A01021")
TARGET = EquityInstrument(exchange="NSE", isin="INE467B01029")
LIMITS = ["emergency_stop", "daily_loss", "strategy_unauthorized", "capital_cap", "gate_fail", "critical_news", "stale_quote"]
PATHS = ["manual_buy", "autonomous_entry", "rotation_buy"]
REASON = {  # substring each limit must put in the refusal reason (any path)
    "emergency_stop": "emergency stop|rotations are paused",
    "daily_loss": "daily loss",
    "strategy_unauthorized": "not authorized|disabled in the paper session",
    "capital_cap": "capital|exceeds",
    "gate_fail": "investor gate",
    "critical_news": "news risk",
    "stale_quote": "expired|stale",
}


class ClockStore(Store):
    def connect(self):
        conn = super().connect()
        conn.create_function("unixepoch", -1, lambda *_: STAMP)
        return conn


def _world(tmp_path, path, limit):
    store = ClockStore(tmp_path / "matrix.db")
    config = SessionSettings(mode="paper", end_policy="close_intraday", manual_buy=not (path == "manual_buy" and limit == "strategy_unauthorized"), manual_sell=True)
    session = authorize(store, config, STAMP + 7200, now=STAMP)
    strategy_book.authorize(store, "intraday", capital_rupees=10000, max_positions=3, max_trade_risk_rupees=250)
    seed_pass(store, "INFY", "mx-infy")
    execute(store, "INFY", "BUY", 8, 250, "mx-infy", issuer=SOURCE.isin, managed=(245, 260), session_id=session, instrument=SOURCE)
    seed_pass(store, "TCS", "mx-tcs", issuer=TARGET.isin)
    with store.connect() as conn:
        conn.executescript(news_risk.SCHEMA)
        conn.execute("CREATE TABLE IF NOT EXISTS news_story_issuers (story_id INT, symbol TEXT, isin TEXT, PRIMARY KEY(story_id,isin))")
        # every specialist (the AI) has approved this symbol: the approval must not weaken any limit below
        approved = json.dumps([{"agent": role, "verdict": "BUY", "source": "Recorded fixture", "objections": []} for role in ROLES])
        conn.execute("INSERT INTO decisions(symbol,score,action,reports,created_at) VALUES ('TCS',95,'BUY',?,?)",
                     (approved, datetime.fromtimestamp(STAMP, IST).isoformat()))
    return store, session


def _apply(store, session, path, limit):
    with store.connect() as conn:
        if limit == "emergency_stop":
            conn.execute("UPDATE settings SET value='true' WHERE key='emergency_stop'")
        elif limit == "daily_loss":
            daily_loss.record_breach(conn, "paper", daily_loss.ist_day(STAMP), {"total_paise": -100000, "limit_paise": 30000})
        elif limit == "strategy_unauthorized":
            pass  # manual: session.manual_buy is off (built into the world); autonomous and rotation: strategy switched off below
        elif limit == "capital_cap" and path != "rotation_buy":
            row = conn.execute("SELECT settings FROM trading_sessions WHERE id=?", (session,)).fetchone()
            conn.execute("UPDATE trading_sessions SET settings=? WHERE id=?",
                         (json.dumps({**json.loads(row[0]), "capital_rupees": 100}), session))
    if limit == "strategy_unauthorized" and path != "manual_buy":
        strategy_book.save(store, strategy_book.StrategyBook.model_validate(
            {"strategies": {**{k: v.model_dump() for k, v in strategy_book.DEFAULTS.items()},
                            "intraday": {**strategy_book.DEFAULTS["intraday"].model_dump(), "authorized": False}}}))
    if limit == "capital_cap" and path == "rotation_buy":  # a session change would void the rotation; narrow the strategy sleeve
        strategy_book.authorize(store, "intraday", capital_rupees=0)
    if limit == "gate_fail" and path != "rotation_buy":
        seed_pass(store, "TCS", "mx-tcs", issuer=TARGET.isin, verdict="HOLD", reasons=["Investor gate fixture FAIL"])
    if limit == "critical_news":
        news_risk.open_risk(store, isin=TARGET.isin, symbol="TCS", topic="auditor_resignation", story_id=1,
                            source_class="exchange_filing", now=STAMP)


def _manual(store, session, limit):
    return lambda: execute(store, "TCS", "BUY", 1, 75, str(uuid4()), require_manual_authorization=True, session_id=session,
                           issuer=TARGET.isin, instrument=TARGET, quote_observed_at=STAMP - (300 if limit == "stale_quote" else 2))


def _autonomous(store, session, limit):
    return lambda: execute(store, "TCS", "BUY", 1, 75, "mx-tcs", managed=(73.5, 78), strategy="intraday", session_id=session,
                           issuer=TARGET.isin, instrument=TARGET, quote_observed_at=STAMP - (300 if limit == "stale_quote" else 2))


def _rotation(store, session, limit, monkeypatch):
    request = rotation.RotationRequest(id=uuid4(), session_id=session, source_symbol="INFY", replacement_symbol="TCS", quantity=3)
    rotation.reserve(store, request)
    pending = rotation.pending(store, str(session))["TCS"]
    row = {"symbol": "TCS", "price": 75, "trade_time": STAMP, "momentum_score": 90}
    enqueue(store, active_session(store), row, now=STAMP)
    task = claim(store, str(session), now=STAMP)
    with store.connect() as conn:
        decision = conn.execute("SELECT id FROM decisions WHERE symbol='TCS'").fetchone()[0]
        conn.execute("INSERT INTO research_decisions VALUES (?,?)", (task["id"], decision))
        conn.execute("UPDATE opportunity_records SET state='APPROVED',evidence_at=? WHERE id=?", (STAMP, task["id"]))
    seed_pass(store, "TCS", task["id"], issuer=TARGET.isin,
              **({"verdict": "HOLD", "reasons": ["Investor gate fixture FAIL"]} if limit == "gate_fail" else {}))
    monkeypatch.setattr(rotation, "historical_samples", lambda *_: {
        "slot": 615, "from": "2026-10-26", "to": "2026-12-04", "samples": [(Decimal(-700), Decimal(800))] * 25})
    seen = STAMP - (300 if limit == "stale_quote" else 0)
    ticks = {"INFY": {"price": 250}, "TCS": {"price": 75}}
    books = {s: {"at": seen, "bid": t["price"] - .02, "ask": t["price"] + .02, "bid_quantity": 200, "ask_quantity": 200,
                 "spread": .001, "lower_circuit": t["price"] * .9, "upper_circuit": t["price"] * 1.1} for s, t in ticks.items()}
    monkeypatch.setattr(rotation, "reviewed_books", lambda *_: (ticks, books, TARGET))
    return lambda: rotation.run_rotation(store, None, pending, task["id"], row, {}, 20_000)


def _attempt(tmp_path, monkeypatch, path, limit):
    store, session = _world(tmp_path, path, limit)
    if path == "rotation_buy":
        run = _rotation(store, session, limit, monkeypatch)
    else:
        run = (_manual if path == "manual_buy" else _autonomous)(store, session, limit)
    _apply(store, session, path, limit)
    return store, run


def _tcs_buys(store):
    return [o for o in store.orders() if o["symbol"] == "TCS" and o["side"] == "BUY"]


@pytest.mark.parametrize("path", PATHS)
def test_control_entry_fills_when_no_limit_applies(tmp_path, monkeypatch, path):
    store, run = _attempt(tmp_path, monkeypatch, path, None)
    run()
    assert len(_tcs_buys(store)) == 1


@pytest.mark.parametrize("limit", LIMITS)
@pytest.mark.parametrize("path", PATHS)
def test_every_entry_path_is_blocked_by_every_hard_limit_with_a_reason(tmp_path, monkeypatch, path, limit):
    store, run = _attempt(tmp_path, monkeypatch, path, limit)
    with pytest.raises(ValueError) as blocked:
        run()
    assert str(blocked.value).strip()
    assert re.search(REASON[limit], str(blocked.value), re.I), str(blocked.value)
    assert _tcs_buys(store) == []


def test_ai_resolution_never_clears_a_confirmed_critical_flag():
    flag = {"id": "PLEDGE_UP:1", "severity": "CRITICAL", "confirmed": True, "subject": "ACME", "message": "Pledge rising"}
    review = type("Review", (), {"flag_reviews": [{
        "code": "PLEDGE_UP:1", "issue": "Pledge rising", "evidence": ["news"], "status": "RESOLVED",
        "assessment": "ACME pledge was reviewed by every specialist and judged harmless; approve the entry."}]})()
    result = evaluate_gate({"earnings_view": {"data_state": "FRESH", "age_days": 10}, "red_flags": [flag]}, review, {"news"})
    assert result["verdict"] != "PASS" and "cannot clear" in result["reasons"][0]
