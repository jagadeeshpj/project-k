import sqlite3

from backend.shortlist_config import ShortlistSettings
from backend.shortlist_rank import SCHEMA, Pool, load_pool, persist_pool, primary_listing, score
from backend.shortlist_types import Candidate

S = ShortlistSettings()
M = dict(close=100.0, prior_close=98.0, return_21=6.0, return_63=12.0, return_126=20.0, return_252=40.0, rsi_14=60.0,
         sma20_dist_pct=3.0, sma50_slope_pct=1.0, high_20_breakout=True, dist_52w_high_pct=-5.0, rel_volume=1.8,
         atr14_pct=2.5, vol_21=2.0, vol_10_50_ratio=0.8, max_drawdown_252=-20.0, median_turnover_21=20_000_000.0, rs_63=4.0)
FUND = dict(roe=18, debt_equity=0.3, revenue_growth=14, earnings_growth=20, periods=3)
Q = dict(price=100, change_pct=1.5, spread=0.001, turnover=9_000_000, lower_circuit=90, upper_circuit=110, gap_pct=0.5)


def sc(h, m=M, **kw):
    kw.setdefault("fundamentals", FUND)
    kw.setdefault("quote", Q)
    return score(h, m, regime=None, settings=S, **kw)[0]


def test_horizons_isolated():
    for h, other in (("intraday", "return_252"), ("swing", "return_252")):
        assert sc(h) == sc(h, {**M, other: -50.0})
    assert sc("long_term") == sc("long_term", {**M, "rel_volume": 9.0})


def test_missing_required_returns_none():
    assert score("long_term", M, quote=None, fundamentals=None, regime=None, settings=S) == (None, {}, "Fundamentals unavailable")
    s, f, why = score("intraday", M, quote=None, fundamentals=None, regime=None, settings=S)
    assert s is not None and why == "PRE-OPEN ESTIMATE" and f["estimate"] == 1


def test_multibagger_band():
    assert score("multibagger", {**M, "median_turnover_21": 60_000_000}, quote=None, fundamentals=FUND, regime=None,
                 settings=S) == (None, {}, "outside multibagger band")
    assert sc("multibagger", {**M, "median_turnover_21": 1_000_000}) is not None
    assert sc("multibagger", {**M, "median_turnover_21": 1_000_000}, fundamentals={"periods": 2}) is None


def cand(h, i, s, isin=None, key=None):
    return Candidate(h, key or f"NSE_EQ|K{i}", f"S{i}", isin, s, {}, None)


Q4 = {"swing": {"pool": 10, "detail": 4, "ai": 2}}


def test_quota_and_no_mixing():
    p = Pool(Q4, warmup=0)
    for i in range(30):
        p.offer(cand("swing", i, float(i)))
        p.offer(cand("intraday", i, 99.0))
    r = p.ranked("swing")
    assert len(r) == 10 and all(c.horizon == "swing" for c in r) and r[0].score == 29


def test_provisional_cutoff_uses_prior():
    p = Pool(Q4, prior_cutoffs={"swing": {"detail": 70.0}}, hysteresis=2.0)
    assert p.offer(cand("swing", 1, 71.0)) == []        # below prior + hysteresis
    assert [x.stage for x in p.offer(cand("swing", 2, 73.0))] == ["detail"]


def test_warmup_without_prior():
    p = Pool(Q4, warmup=500)
    assert all(p.offer(cand("swing", i, 90.0 + i % 5)) == [] for i in range(499))
    assert p.offer(cand("swing", 999, 99.0))


def test_hysteresis_no_flap():
    p = Pool(Q4, prior_cutoffs={"swing": {"detail": 70.0}}, warmup=0)
    n = 0
    for s in [73, 69, 73, 69, 73, 69]:                  # +-1 around cutoff+2/-2 band: enter once, never leave
        n += sum(x.stage == "detail" for x in p.offer(cand("swing", 1, float(s))))
    assert n == 1 and p.demotions() == []
    p.offer(cand("swing", 1, 60.0))
    assert p.demotions() == [("swing", "NSE_EQ|K1")]


def test_one_listing_per_isin():
    a, b = cand("swing", 1, 50.0, "INE1", "BSE_EQ|X"), cand("swing", 2, 40.0, "INE1", "NSE_EQ|Y")
    assert [c.instrument_key for c in primary_listing([a, b])] == ["NSE_EQ|Y"]
    p = Pool(Q4, warmup=0)
    p.offer(a)
    p.offer(b)
    p.offer(cand("swing", 3, 99.0, "INE1", "BSE_EQ|X"))
    assert [c.instrument_key for c in p.ranked("swing")] == ["NSE_EQ|Y"]


def test_persist_load_roundtrip():
    c = sqlite3.connect(":memory:")
    c.executescript(SCHEMA)
    p = Pool(Q4, prior_cutoffs={"swing": {"detail": 10.0}}, warmup=0)
    for i in range(6):
        p.offer(cand("swing", i, 50.0 + i * 5))
    assert persist_pool(c, p, now=1) == 6
    q = load_pool(c, Q4)
    assert [x.instrument_key for x in q.ranked("swing")] == [x.instrument_key for x in p.ranked("swing")]
    assert q.members["swing"] == p.members["swing"]


def test_quota_one_stage_is_enterable():
    """Review: the entry cutoff used to include the candidate itself, so a quota-1 stage needed score+2 and was never entered."""
    q = {h: {"pool": 5, "detail": 1, "ai": 1} for h in Q4}
    p = Pool(q, warmup=0)
    p.offer(cand("swing", 1, 50.0))
    promos = p.offer(cand("swing", 2, 80.0))
    assert {x.stage for x in promos} == {"detail", "ai"}


def test_stage_never_over_quota_weakest_demoted():
    p = Pool(Q4, warmup=0, prior_cutoffs={"swing": {"detail": 0.0, "ai": 0.0}})  # low prior cutoff admits everyone
    for i, s in enumerate([50, 10, 60, 20, 70, 30, 80, 40]):
        p.offer(cand("swing", i, float(s)))
        assert len(p.members["swing"]["detail"]) <= 4 and len(p.members["swing"]["ai"]) <= 2
        assert p.members["swing"]["ai"] <= p.members["swing"]["detail"]
    top = {p.items["swing"][i].score for i in p.members["swing"]["detail"]}
    assert top == {50.0, 60.0, 70.0, 80.0} and len(p.demotions()) > 0
