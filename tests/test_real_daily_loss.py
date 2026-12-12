"""Real-ledger daily loss: held shares are marked independently of the order's limit price; previews never persist a breach."""
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from backend import daily_loss, real_ledger
from backend.core import Store, utcnow
from backend.real_broker import preview_order
from backend.real_risk import RealRiskLimits, validate_real


@pytest.fixture
def conn(tmp_path, monkeypatch):
    marks = {}
    monkeypatch.setattr(daily_loss, "marks_for_holdings", lambda c, ledger, now: (dict(marks), [s for s in real_ledger.positions(c) if s not in marks]),
                        raising=False)
    with Store(str(tmp_path / "dl.db")).connect() as c:
        c.execute("INSERT INTO real_cash_events(kind,amount_paise,created_at) VALUES ('DEPOSIT',100000000,?)", (utcnow(),))
        c.execute("INSERT INTO real_positions(symbol,quantity,average_price_paise,updated_at) VALUES ('X',10,100000,?)", (utcnow(),))
        c.marks = marks
        yield c


def breach_rows(c):
    return c.execute("SELECT COUNT(*) FROM settings WHERE key LIKE 'daily_loss_breach:real:%'").fetchone()[0]


def test_high_limit_price_cannot_hide_held_loss(conn):
    conn.marks["X"] = 70000  # Rs 3,000 loss on 10 held shares vs Rs 2,000 limit
    r = validate_real(conn, "X", "BUY", 1, 200000)
    assert any("daily loss" in x.lower() for x in r["reasons"]) and r["limits"]["day_pnl_paise"] == -300000


def test_low_limit_price_cannot_create_breach(conn):
    conn.marks["X"] = 100000  # flat
    r = validate_real(conn, "X", "BUY", 1, 100)
    assert not any("daily loss" in x.lower() for x in r["reasons"]) and breach_rows(conn) == 0


def test_missing_mark_blocks_fail_closed(conn):
    r = validate_real(conn, "Y", "BUY", 1, 10000)
    assert not r["ok"] and any("mark unavailable" in x.lower() for x in r["reasons"]) and breach_rows(conn) == 0


def test_preview_never_writes_breach(conn):
    conn.marks["X"] = 70000
    out = preview_order(conn, "X", "BUY", 1, 1000.0, None)
    risk = next(c for c in out["checks"] if c["name"] == "Independent risk validation")
    assert not risk["ok"] and "daily loss" in risk["detail"].lower() and breach_rows(conn) == 0


def test_daily_loss_limit_must_be_at_least_one_rupee():
    with pytest.raises(ValidationError):
        RealRiskLimits(max_daily_loss_rupees=0)
    assert RealRiskLimits(max_daily_loss_rupees=1).max_daily_loss_rupees == 1


def test_day_stats_ist_midnight_boundary(conn):
    midnight = datetime(2026, 12, 11, 18, 30, tzinfo=timezone.utc)  # 2026-12-12 00:00 IST
    stamps = [midnight - timedelta(microseconds=1), midnight, midnight + timedelta(hours=23, minutes=59, seconds=59),
              midnight - timedelta(days=1), midnight + timedelta(days=1)]
    for t in stamps:
        conn.execute("INSERT INTO real_orders(symbol,side,quantity,price_paise,status,created_at) VALUES ('X','BUY',1,1,'FILLED',?)",
                     (t.isoformat(),))
    for day in ("2026-12-10", "2026-12-11", "2026-12-12", "2026-12-13"):  # same answer as the Python IST-day filter
        expected = sum(daily_loss.ist_day(t) == day for t in stamps)
        assert real_ledger.day_stats(conn, day)["orders"] == expected
    assert real_ledger.day_stats(conn, "2026-12-12")["orders"] == 2
