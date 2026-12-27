import socket
import sqlite3
from dataclasses import replace

import pytest

from backend.shortlist_config import ShortlistSettings
from backend.shortlist_detail import (EvidenceSources, SCHEMA, build_dossier, default_sources, load_dossier,
                                      save_dossier)
from backend.shortlist_features import FeatureRow
from backend.shortlist_types import Candidate

S = ShortlistSettings()
M = dict(close=100.0, prior_close=98.0, return_21=6.0, return_63=12.0, return_126=20.0, return_252=40.0, rsi_14=60.0,
         sma20_dist_pct=3.0, sma50_slope_pct=1.0, high_20_breakout=True, dist_52w_high_pct=-5.0, rel_volume=1.8,
         atr14_pct=2.5, vol_21=2.0, vol_10_50_ratio=0.8, max_drawdown_252=-20.0, median_turnover_21=20_000_000.0, rs_63=4.0)
FUND = dict(roe=18, debt_equity=0.3, revenue_growth=14, earnings_growth=20, periods=3)
Q = dict(price=100, change_pct=1.5, spread=0.001, turnover=9_000_000, lower_circuit=90, upper_circuit=110, gap_pct=0.5)
ISIN = "INE000A01010"
F = FeatureRow("NSE_EQ|" + ISIN, "X", "2026-12-10", 300, "CANDLE_CACHE", M, None, "h")


def cand(h="swing", sym="X"):
    return Candidate(h, "NSE_EQ|" + ISIN, sym, ISIN, 60.0, {}, None)


def build(h="swing", quote=Q, **src):
    return build_dossier(cand(h), F, quote=quote, sources=EvidenceSources(**src), settings=S, now=1000, policy_digest="p")


def test_long_term_requires_fundamentals():
    d = build("long_term")
    assert d.passes is False and d.status == "INCOMPLETE" and d.blockers == ["Fundamentals unavailable"] and d.score is None
    assert build("long_term", financials=lambda isin: FUND).passes


def test_issuer_wide_gate_hold():
    gate = lambda s, i: [{"id": 1, "symbol": "NSE:X", "verdict": "PASS"}, {"id": 2, "symbol": "BSE:X", "verdict": "HOLD"}]
    d = build(gate=gate)
    assert not d.passes and d.status == "BLOCKED" and any("HOLD on BSE:X" in b for b in d.blockers)
    assert build(gate=lambda s, i: [{"id": 1, "symbol": "NSE:X", "verdict": "PASS"}]).passes


def test_intel_hold_blocks():
    d = build(risk_block=lambda s, i: {"source": "intel_hold", "reason": "confidential"})
    assert not d.passes and "Risk block: confidential" in d.blockers
    assert not build(red_flags=lambda i: [{"code": "GOVERNANCE", "severity": "CRITICAL"}]).passes
    assert build(red_flags=lambda i: [{"code": "PLEDGE_UP", "severity": "WARNING"}]).passes


def test_fingerprint_changes_only_on_material_change():
    base = build(events=lambda s, i: [{"id": 5}]).fingerprint
    assert build(events=lambda s, i: [{"id": 5}]).fingerprint == base
    assert build(events=lambda s, i: [{"id": 5}, {"id": 6}]).fingerprint != base
    # default_sources scopes events to the issuer: another issuer's event never reaches the fingerprint
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE intel_events(id INTEGER PRIMARY KEY, symbol TEXT, category TEXT, materiality INT)")
    c.execute("INSERT INTO intel_events VALUES(5,'X','news',50)")
    c.commit()

    class St:
        def connect(self):
            return c
    ev = default_sources(St()).events
    before = ev("NSE:X", ISIN)
    c.execute("INSERT INTO intel_events VALUES(9,'OTHER','news',50)")
    c.commit()
    assert ev("NSE:X", ISIN) == before
    c.execute("INSERT INTO intel_events VALUES(10,'X','news',50)")
    c.commit()
    assert ev("NSE:X", ISIN) != before


def test_default_sources_never_touch_network(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("network")
    monkeypatch.setattr(socket.socket, "connect", boom)
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row

    class St:
        def connect(self):
            return c
    src = default_sources(St())  # empty DB: every source degrades to "no evidence"
    d = build_dossier(cand("long_term"), F, quote=None, sources=src, settings=S, now=1, policy_digest="p")
    assert d.status == "INCOMPLETE" and src.financials(ISIN) is None and src.gate("NSE:X", ISIN) == []


def test_news_defaults_empty_until_wired():
    assert EvidenceSources().news("X") == []
    assert default_sources(type("St", (), {"connect": lambda s: sqlite3.connect(":memory:")})()).news("X") == []


def test_circuit_proximity_and_illiquid_blockers():
    d = build(quote={**Q, "price": 109.95})
    assert not d.passes and "Price near an exchange circuit limit" in d.blockers
    d = build(quote={**Q, "turnover": 100_000})
    assert not d.passes and any(b.startswith("Illiquid") for b in d.blockers)
    assert build(quote=None).passes  # no quote: unavailable, not a blocker, for non-intraday


def test_save_load_roundtrip():
    c = sqlite3.connect(":memory:")
    c.executescript(SCHEMA)
    d = build()
    assert save_dossier(c, d) is True and save_dossier(c, d) is False
    got = load_dossier(c, "X", "swing")
    assert got == d and got.parts == d.parts
    assert save_dossier(c, build(events=lambda s, i: [{"id": 1}])) is True
    assert load_dossier(c, "X", "intraday") is None


def test_cached_financial_isins_one_query(tmp_path):
    import time
    from backend.core import Store
    from backend.shortlist_detail import FINANCIALS_KEY, cached_financial_isins
    store = Store(str(tmp_path / "f.db"))
    with store.connect() as c:
        c.execute("CREATE TABLE IF NOT EXISTS research_cache(key TEXT PRIMARY KEY, body TEXT, expires INT)")
        c.execute("INSERT INTO research_cache(key,body,expires) VALUES (?,?,?)", (FINANCIALS_KEY + "A", "{}", int(time.time()) + 60))
        c.execute("INSERT INTO research_cache(key,body,expires) VALUES (?,?,?)", (FINANCIALS_KEY + "B", "{}", int(time.time()) - 60))
    assert cached_financial_isins(store, {"A", "B", "C"}) == {"A"}


def test_fundamentals_picks_newest_period_regardless_of_order():
    from backend.shortlist_detail import _fundamentals
    newest = {"period_ending": "2026-03-31", "revenue_yoy_pct": 12.5, "earnings_yoy_pct": 18.0,
              "total_assets_cr": 200.0, "total_liabilities_cr": 50.0}
    oldest = {"period_ending": "2023-03-31", "revenue_yoy_pct": None, "earnings_yoy_pct": None,
              "total_assets_cr": 100.0, "total_liabilities_cr": 40.0}
    assert _fundamentals([newest, oldest]) == _fundamentals([oldest, newest])
    got = _fundamentals([newest, oldest])
    assert got["periods"] == 2 and got["revenue_growth"] == 12.5 and got["earnings_growth"] == 18.0


def test_dossier_fingerprint_stable_across_pass_id_bump_but_changes_on_hold():
    d1 = build(gate=lambda s, i: [{"id": 212, "symbol": "NSE:X", "verdict": "PASS"}])
    d2 = build(gate=lambda s, i: [{"id": 216, "symbol": "NSE:X", "verdict": "PASS"}])
    d3 = build(gate=lambda s, i: [{"id": 217, "symbol": "NSE:X", "verdict": "HOLD"}])
    assert d1.fingerprint == d2.fingerprint
    assert d1.parts.gate_status == "PASS" and d2.parts.gate_verdict_id == 216
    assert d1.fingerprint != d3.fingerprint and d3.parts.gate_status == "HOLD"
    # Backward compat: old serialized parts without gate_status still load cleanly.
    c = sqlite3.connect(":memory:")
    c.executescript(SCHEMA)
    save_dossier(c, d1)
    import json
    raw = json.loads(c.execute("SELECT sources FROM shortlist_dossiers").fetchone()[0])
    raw["parts"].pop("gate_status", None)
    c.execute("UPDATE shortlist_dossiers SET sources=?", (json.dumps(raw),))
    assert load_dossier(c, "X", "swing").parts.gate_status is None
