import random
import socket
import sqlite3
import threading
from datetime import date

import pytest

from backend import shortlist_features as sf
from backend import shortlist_fixtures as fx
from backend import shortlist_rank as rank
from backend import shortlist_resident as resident
from backend.core import Store
from backend.shortlist_config import ShortlistSettings, quotas
from backend.shortlist_types import HORIZONS, Candidate

S = ShortlistSettings()
Q = quotas(S, "market")
FUND = {"roe": 15.0, "debt_equity": 0.5, "revenue_growth": 10.0, "earnings_growth": 10.0, "ownership_signal": 0.0, "periods": 4}


@pytest.fixture(scope="module")
def seeded(tmp_path_factory):
    """600 synthetic listings (about 15% NSE/BSE pairs sharing an ISIN) x 260 sessions, warm features."""
    u = fx.make_universe(600, 260, end=date(2026, 12, 4))
    store = Store(str(tmp_path_factory.mktemp("resident") / "r.db"))
    fx.write_bars(store, u)
    keys = sorted(u.instruments)
    ref = {"NSE": u.sessions[-1], "BSE": u.sessions[-1]}
    rows = [r for part in sf.stream_features(store, keys, chunk=250, reference=ref) for r in part]
    return u, rows


def current_path(u, rows, quota=Q):
    """The pipeline's Stage-2 loop: score every listing for every horizon and stream it into the Pool."""
    pool = rank.Pool(quota)
    for r in rows:
        ins = u.instruments[r.instrument_key]
        for h in HORIZONS:
            if quota[h]["pool"]:
                pts, f, why = rank.score(h, r.metrics, quote=None, fundamentals=FUND, settings=S)
                pool.offer(Candidate(h, r.instrument_key, ins["symbol"], ins["isin"], pts, f, why))
    return {h: [(c.instrument_key, c.score, c.reason) for c in pool.ranked(h)] for h in HORIZONS}


def built(u, rows, quota=Q):
    res = resident.ResidentShortlist()
    res.update(rows, u.instruments, dict.fromkeys(u.instruments, FUND))
    return res, res.rebuild(quota, settings=S, now=1.0)


def view(snap):
    return {h: [(c.instrument_key, c.score, c.reason) for c in snap.horizons[h]] for h in HORIZONS}


ALL = {h: {"pool": 10_000, "detail": 0, "ai": 0} for h in HORIZONS}  # every representative listing, fully ranked


@pytest.mark.parametrize("quota", [Q, ALL], ids=["production_quotas", "full_ranking"])
@pytest.mark.parametrize("order", ["bse_first", "nse_first"])
def test_parity_with_current_path_both_venue_orders(seeded, order, quota):
    u, rows = seeded
    ordered = sorted(rows, key=lambda r: r.instrument_key, reverse=order == "nse_first")  # BSE_EQ sorts before NSE_EQ
    want = current_path(u, ordered, quota)
    _, snap = built(u, rows, quota)
    assert view(snap) == want
    assert all(want[h] for h in HORIZONS)
    for h in HORIZONS:  # one listing per ISIN
        assert len({u.instruments[k]["isin"] for k, _, _ in want[h]}) == len(want[h])
    if quota is ALL:  # the fixture exercises MR-52: a BSE listing stands in where its NSE sibling scores None
        assert any(k.startswith("BSE_EQ|") and f"NSE_EQ|{u.instruments[k]['isin']}" in u.instruments
                   for k, _, _ in want["multibagger"])


def test_rank_input_order_does_not_matter(seeded):
    u, rows = seeded
    shuffled = rows[:]
    random.Random(3).shuffle(shuffled)
    assert view(built(u, shuffled)[1]) == view(built(u, rows)[1])


def cand_row(key, metrics):
    return sf.FeatureRow(key, key.split("|")[1], "2026-12-04", 260, "X", metrics, None, "h")


M = dict(close=100.0, prior_close=98.0, return_21=6.0, return_63=12.0, return_126=20.0, return_252=40.0, rsi_14=60.0,
         sma20_dist_pct=3.0, sma50_slope_pct=1.0, high_20_breakout=True, dist_52w_high_pct=-5.0, rel_volume=1.8,
         atr14_pct=2.5, vol_21=2.0, vol_10_50_ratio=0.8, max_drawdown_252=-20.0, median_turnover_21=20_000_000.0, rs_63=4.0)


def listing(key):
    return {"symbol": key.split("|")[1], "isin": key.split("|")[1]}


def test_tie_break_is_instrument_key_whatever_the_insertion_order():
    keys = [f"NSE_EQ|T{i:03d}" for i in range(12)]
    q = {h: {"pool": 0, "detail": 0, "ai": 0} for h in HORIZONS}
    q["swing"] = {"pool": 5, "detail": 0, "ai": 0}
    outs = set()
    for seed in range(5):
        order = keys[:]
        random.Random(seed).shuffle(order)
        res = resident.ResidentShortlist()
        res.update([cand_row(k, M) for k in order], {k: listing(k) for k in keys}, {})
        outs.add(tuple(c.instrument_key for c in res.rebuild(q, settings=S, now=1.0).horizons["swing"]))
        pool = rank.Pool(q)
        for k in order:
            pts, f, why = rank.score("swing", M, settings=S)
            pool.offer(Candidate("swing", k, k, k.split("|")[1], pts, f, why))
        outs.add(tuple(c.instrument_key for c in pool.ranked("swing")))
    assert outs == {tuple(keys[:5])}  # identical scores: lowest instrument_key ranks first, in both paths


def test_nse_kept_when_bse_scores_none():
    nse, bse = "NSE_EQ|INE000000001", "BSE_EQ|INE000000001"
    ins = {nse: {"symbol": "A", "isin": "INE000000001"}, bse: {"symbol": "BSE:A", "isin": "INE000000001"}}
    rows = [cand_row(nse, M), cand_row(bse, {**M, "median_turnover_21": None})]  # BSE has no turnover: every horizon None
    for order in (rows, rows[::-1]):
        res = resident.ResidentShortlist()
        res.update(order, ins, {})
        snap = res.rebuild(Q, settings=S, now=1.0)
        assert [c.instrument_key for c in snap.horizons["swing"]] == [nse]


def test_snapshot_is_immutable_and_swapped_atomically(seeded, monkeypatch):
    u, rows = seeded
    res, first = built(u, rows)
    assert res.current() is first and first.generation == 1
    with pytest.raises((TypeError, AttributeError)):
        first.horizons["swing"] = ()
    with pytest.raises(TypeError):
        first.horizons["swing"][0].factors["momentum"] = 1.0
    paused, release, real = threading.Event(), threading.Event(), rank.score
    calls = 0

    def slow(*a, **k):  # pause the rebuild half way through scoring
        nonlocal calls
        calls += 1
        if calls == len(rows):
            paused.set()
            release.wait(10)
        return real(*a, **k)
    monkeypatch.setattr(rank, "score", slow)
    worker = threading.Thread(target=lambda: res.rebuild(Q, settings=S, now=2.0))
    worker.start()
    assert paused.wait(10)
    during = res.current()
    release.set()
    worker.join(10)
    after = res.current()
    assert during is first                                    # the reader keeps the complete old generation
    assert after.generation == 2 and view(after) == view(first)
    assert all(len(after.horizons[h]) == Q[h]["pool"] for h in HORIZONS)


def test_rank_path_reads_no_database_and_no_network(seeded, monkeypatch):
    u, rows = seeded
    res = resident.ResidentShortlist()
    res.update(rows, u.instruments, dict.fromkeys(u.instruments, FUND))

    def refuse(*a, **k):
        raise AssertionError("I/O on the resident rank path")
    monkeypatch.setattr(sqlite3, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    snap = res.rebuild(Q, settings=S, now=1.0)
    assert all(snap.horizons[h] for h in HORIZONS)


def test_incremental_update_of_one_changed_listing(seeded):
    u, rows = seeded
    res, before = built(u, rows)
    last = before.horizons["swing"][-1]
    row = next(r for r in rows if r.instrument_key == last.instrument_key)
    res.update([cand_row(row.instrument_key, {**row.metrics, "return_21": 80.0})], u.instruments, {})
    after = res.rebuild(Q, settings=S, now=2.0)
    keys = [c.instrument_key for c in after.horizons["swing"]]
    assert keys.index(last.instrument_key) < len(keys) - 1  # the changed listing moved up
    assert [k for k in keys if k != last.instrument_key] == [c.instrument_key for c in before.horizons["swing"][:-1]]
    assert after.listings == before.listings


def test_retain_drops_listings_that_left_the_universe(seeded):
    u, rows = seeded
    res, before = built(u, rows)
    top = before.horizons["swing"][0].instrument_key
    res.retain(set(u.instruments) - {top})
    after = res.rebuild(Q, settings=S, now=2.0)
    assert top not in {c.instrument_key for h in HORIZONS for c in after.horizons[h]}
    assert after.listings == before.listings - 1
