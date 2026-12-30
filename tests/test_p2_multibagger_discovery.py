"""Phase 2 tests: long-term & multibagger discovery diagnostics, data completeness, and horizon coverage."""
import asyncio
import json
import sqlite3
from datetime import datetime
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import shortlist_brain, shortlist_pipeline as sp, shortlist_rank as rank
from backend import shortlist_research, shortlist_store as sstore, shortlist_triggers, tracking
from backend.core import Store
from backend.lifecycle import IST
from backend.shortlist_config import ShortlistSettings, save_settings
from backend.shortlist_detail import EvidenceSources
from backend.shortlist_features import FeatureRow
from backend.shortlist_recovery import ensure_schema
from backend.shortlist_routes import shortlist_router
from backend.shortlist_types import HORIZONS

S = ShortlistSettings()
# Saturday afternoon IST -> weekend_holiday window (no broad live quotes needed for discovery test)
WEEKEND_NOW = int(datetime(2026, 12, 12, 14, 0, tzinfo=IST).timestamp())
REF_DATE = "2026-12-11"

BASE_METRICS = dict(
    close=400.0,
    prior_close=392.0,
    return_21=5.0,
    return_63=12.0,
    return_126=22.0,
    return_252=45.0,
    rsi_14=58.0,
    sma20_dist_pct=3.0,
    sma50_slope_pct=1.5,
    high_20_breakout=True,
    dist_52w_high_pct=-6.0,
    rel_volume=1.6,
    atr14_pct=2.2,
    vol_21=1.8,
    vol_10_50_ratio=0.85,
    max_drawdown_252=-18.0,
    median_turnover_21=5_000_000.0,
    rs_63=6.0,
)

FRESH_FUND = dict(
    roe=20.0,
    debt_equity=0.25,
    revenue_growth=18.0,
    earnings_growth=25.0,
    ownership_signal=0.5,
    periods=4,
    reported_age_days=45,
)


class _Clock:
    def __init__(self, t=WEEKEND_NOW):
        self.t = t
        self.m = 1000.0

    def time(self):
        return self.t

    def monotonic(self):
        return self.m


def _feat(key: str, symbol: str, bars: int, metrics: dict) -> FeatureRow:
    return FeatureRow(
        instrument_key=key,
        symbol=symbol,
        session_date=REF_DATE,
        inputs_hash=f"h-{key}",
        bars=bars,
        source="CANDLE_CACHE",
        metrics=metrics,
        reason=None,
    )


def _setup_store(tmp_path, db_name="p2.db"):
    store = Store(str(tmp_path / db_name))
    with store.connect() as conn:
        sstore.init(conn)
        shortlist_triggers.init(conn)
        conn.executescript(shortlist_brain.SCHEMA + shortlist_research.SCHEMA + rank.SCHEMA)
        conn.execute(tracking.SCHEMA)
        ensure_schema(conn)
        conn.commit()
    return store


def test_diagnostics_and_rejection_codes():
    # Valid long_term & multibagger
    lt = rank.evaluate_horizon_diagnostics("long_term", BASE_METRICS, fundamentals=FRESH_FUND, settings=S, bars=260)
    mb = rank.evaluate_horizon_diagnostics("multibagger", BASE_METRICS, fundamentals=FRESH_FUND, settings=S, bars=260)
    assert lt["score"] is not None and lt["rejection_code"] is None
    assert mb["score"] is not None and mb["rejection_code"] is None
    assert lt["history_bucket"] == ">=252" and lt["fundamentals_status"] == "fresh"
    assert mb["history_bucket"] == ">=252" and mb["fundamentals_status"] == "fresh"
    assert 0.0 < lt["data_completeness"] <= 1.0
    assert lt["factors"]["data_completeness"] == lt["data_completeness"]
    assert mb["factors"]["data_completeness"] == mb["data_completeness"]

    # score() remains tuple-compatible and exposes the same completeness & score
    pts, factors, reason = rank.score("multibagger", BASE_METRICS, fundamentals=FRESH_FUND, settings=S)
    assert pts == mb["score"] and reason is None
    assert factors["data_completeness"] == mb["data_completeness"]

    # Freshness is backward-compatible when reported_age_days is absent/None, and rejects > 135
    no_age = {k: v for k, v in FRESH_FUND.items() if k != "reported_age_days"}
    assert rank.evaluate_horizon_diagnostics("long_term", BASE_METRICS, fundamentals=no_age, settings=S)["rejection_code"] is None
    none_age = {**FRESH_FUND, "reported_age_days": None}
    assert rank.evaluate_horizon_diagnostics("long_term", BASE_METRICS, fundamentals=none_age, settings=S)["rejection_code"] is None
    boundary_ok = {**FRESH_FUND, "reported_age_days": 135}
    assert rank.evaluate_horizon_diagnostics("multibagger", BASE_METRICS, fundamentals=boundary_ok, settings=S)["rejection_code"] is None
    stale_fund = {**FRESH_FUND, "reported_age_days": 180}
    lt_stale = rank.evaluate_horizon_diagnostics("long_term", BASE_METRICS, fundamentals=stale_fund, settings=S, bars=260)
    mb_stale = rank.evaluate_horizon_diagnostics("multibagger", BASE_METRICS, fundamentals=stale_fund, settings=S, bars=260)
    assert lt_stale["score"] is None and lt_stale["rejection_code"] == "FUNDAMENTALS_STALE"
    assert lt_stale["factors"]["rejection_code"] == "FUNDAMENTALS_STALE" and lt_stale["fundamentals_status"] == "stale"
    assert mb_stale["score"] is None and mb_stale["rejection_code"] == "FUNDAMENTALS_STALE"
    assert mb_stale["factors"]["rejection_code"] == "FUNDAMENTALS_STALE" and mb_stale["fundamentals_status"] == "stale"

    # Missing fundamentals: score() stays backward-compatible (None, {}, reason); diagnostics carry rejection_code
    assert rank.score("long_term", BASE_METRICS, fundamentals=None, settings=S) == (None, {}, "Fundamentals unavailable")
    lt_miss = rank.evaluate_horizon_diagnostics("long_term", BASE_METRICS, fundamentals=None, settings=S, bars=260)
    mb_miss = rank.evaluate_horizon_diagnostics("multibagger", BASE_METRICS, fundamentals=None, settings=S, bars=260)
    assert lt_miss["rejection_code"] == "FUNDAMENTALS_MISSING" and lt_miss["fundamentals_status"] == "missing"
    assert mb_miss["rejection_code"] == "FUNDAMENTALS_MISSING" and mb_miss["fundamentals_status"] == "missing"

    # Insufficient periods (<3)
    mb_2p = rank.evaluate_horizon_diagnostics("multibagger", BASE_METRICS, fundamentals={**FRESH_FUND, "periods": 2},
                                              settings=S, bars=260)
    assert mb_2p["score"] is None and mb_2p["rejection_code"] == "FUNDAMENTALS_INSUFFICIENT_PERIODS"

    # Short history
    short_126 = {**BASE_METRICS, "return_126": None, "return_252": None}
    lt_h = rank.evaluate_horizon_diagnostics("long_term", short_126, fundamentals=FRESH_FUND, settings=S, bars=90)
    assert lt_h["rejection_code"] == "HISTORY_LT_126" and lt_h["history_bucket"] == "63-125"
    short_252 = {**BASE_METRICS, "return_252": None}
    mb_h = rank.evaluate_horizon_diagnostics("multibagger", short_252, fundamentals=FRESH_FUND, settings=S, bars=150)
    assert mb_h["rejection_code"] == "HISTORY_LT_252" and mb_h["history_bucket"] == "126-251"
    tiny_h = rank.evaluate_horizon_diagnostics("intraday", {**BASE_METRICS, "close": None}, settings=S, bars=20)
    assert tiny_h["rejection_code"] == "DAILY_HISTORY_MISSING" and tiny_h["history_bucket"] == "<63"

    # Outside multibagger band (turnover and price)
    band_hi_to = rank.evaluate_horizon_diagnostics(
        "multibagger", {**BASE_METRICS, "median_turnover_21": 60_000_000.0},
        fundamentals=FRESH_FUND, settings=S, bars=260,
    )
    band_hi_px = rank.evaluate_horizon_diagnostics(
        "multibagger", {**BASE_METRICS, "close": 2500.0},
        fundamentals=FRESH_FUND, settings=S, bars=260,
    )
    assert band_hi_to["rejection_code"] == "OUTSIDE_MULTIBAGGER_BAND"
    assert band_hi_px["rejection_code"] == "OUTSIDE_MULTIBAGGER_BAND"

    # Stale daily history
    stale_day = rank.evaluate_horizon_diagnostics(
        "long_term", BASE_METRICS, fundamentals=FRESH_FUND, settings=S,
        stale=True, session_date="2026-12-01", reference_date=REF_DATE, bars=260,
    )
    assert stale_day["rejection_code"] == "STALE_DAILY_HISTORY"

    # Quote rejection code mapping includes STALE_QUOTE helper behavior
    assert rank._quote_rejection_code("Last trade older than 60 seconds") == "STALE_QUOTE"


def test_data_completeness_is_separate_from_quality_score():
    # Identical weighted factor values, different history bucket depth (126-251 vs >=252)
    m_full = {**BASE_METRICS, "return_252": 30.0, "return_126": 30.0}
    m_mid = {**BASE_METRICS, "return_252": None, "return_126": 30.0}
    d_full = rank.evaluate_horizon_diagnostics("long_term", m_full, fundamentals=FRESH_FUND, settings=S, bars=260)
    d_mid = rank.evaluate_horizon_diagnostics("long_term", m_mid, fundamentals=FRESH_FUND, settings=S, bars=140)
    assert d_full["score"] == d_mid["score"]
    assert d_full["data_completeness"] > d_mid["data_completeness"]
    assert d_full["history_bucket"] == ">=252" and d_mid["history_bucket"] == "126-251"


def test_pipeline_horizon_coverage_pool_store_and_telemetry(tmp_path):
    store = _setup_store(tmp_path)
    # Weekend quotas with pool_size=20, detail_size=5, ai_size=2:
    # long_term: pool=9, detail=2, ai=1; multibagger: pool=7, detail=2, ai=1; short_term: pool=4, detail=1, ai=0
    settings = ShortlistSettings(pool_size=20, detail_size=5, ai_size=2, chunk_size=50, market_ai_per_cycle=0)
    save_settings(store, settings)

    universe = []
    feats = {}
    funds = {}

    def add(sym, bars, metrics, fund):
        isin = f"INE{len(universe):09d}"
        key = f"NSE_EQ|{isin}"
        universe.append({"instrument_key": key, "symbol": sym, "isin": isin})
        feats[key] = _feat(key, sym, bars, metrics)
        funds[isin] = fund

    # 7 valid multibagger + long_term (>=252 bars, >=3 periods, inside turnover/price band, fresh fundamentals)
    for i in range(7):
        add(f"MB{i}", 260, {**BASE_METRICS, "close": 300.0 + i * 20, "rs_63": 3.0 + i}, FRESH_FUND)
    # 1 valid long_term (260 bars, turnover above multibagger band)
    add("LT_LARGE", 260, {**BASE_METRICS, "median_turnover_21": 80_000_000.0}, FRESH_FUND)
    # 1 valid long_term (140 bars, <252 so rejected in multibagger with HISTORY_LT_252)
    add("LT_140", 140, {**BASE_METRICS, "return_252": None}, FRESH_FUND)
    # Rejection cases
    add("NO_FUND", 260, BASE_METRICS, None)
    add("STALE_FUND", 260, BASE_METRICS, {**FRESH_FUND, "reported_age_days": 180})
    add("TWO_PERIOD", 260, BASE_METRICS, {**FRESH_FUND, "periods": 2})
    add("SHORT_40", 40, {**BASE_METRICS, "return_63": None, "return_126": None, "return_252": None}, FRESH_FUND)
    add("HIGH_PX", 260, {**BASE_METRICS, "close": 2500.0}, FRESH_FUND)

    total = len(universe)  # 14

    def sources_factory(_store):
        return EvidenceSources(financials=lambda isin: funds.get(isin))

    market = SimpleNamespace(
        status=lambda _s: {"websocket": "DISCONNECTED", "rate_limit_count": 0, "retry_after_seconds": 0, "read_budget": []},
    )
    pipe = sp.ShortlistPipeline(
        market,
        SimpleNamespace(),
        clock=_Clock(),
        sources_factory=sources_factory,
        universe=lambda _store: universe,
        market_settings=lambda _s: SimpleNamespace(enabled=False),
    )

    async def run_discovery():
        ctx = pipe._open(store, settings, "weekend_holiday", frozenset({"stage1"}), False, "startup", WEEKEND_NOW)
        ctx.effective_reference = {"NSE": REF_DATE, "BSE": REF_DATE}
        await pipe._stage2(store, ctx, list(feats.values()))
        stats = pipe._close(store, ctx, "COMPLETE")
        return ctx, stats

    ctx, stats = asyncio.run(run_discovery())

    # Valid candidates entered shortlist_pool with non-null cutoffs, quality scores, and separate data_completeness
    with store.connect() as conn:
        lt_rows = conn.execute(
            "SELECT symbol, score, factors FROM shortlist_pool WHERE horizon='long_term' ORDER BY score DESC"
        ).fetchall()
        mb_rows = conn.execute(
            "SELECT symbol, score, factors FROM shortlist_pool WHERE horizon='multibagger' ORDER BY score DESC"
        ).fetchall()
    assert len(lt_rows) == 9
    assert len(mb_rows) == 7
    assert {r[0] for r in mb_rows} == {f"MB{i}" for i in range(7)}
    for _sym, sc, raw_f in lt_rows + mb_rows:
        f = json.loads(raw_f)
        assert sc is not None and 0.0 <= sc <= 100.0
        assert "data_completeness" in f and 0.0 < f["data_completeness"] <= 1.0

    assert stats["cutoffs"]["long_term"]["pool"] is not None
    assert stats["cutoffs"]["multibagger"]["pool"] is not None

    cov = stats["horizon_coverage"]
    assert set(cov) == set(HORIZONS)

    lt_cov = cov["long_term"]
    assert lt_cov["evaluated"] == total
    assert lt_cov["admitted"] == 11  # 7 MB + LT_LARGE + LT_140 + TWO_PERIOD + HIGH_PX
    assert lt_cov["rejected"] == 3   # NO_FUND + STALE_FUND + SHORT_40
    assert lt_cov["rejection_reasons"] == {
        "FUNDAMENTALS_MISSING": 1,
        "FUNDAMENTALS_STALE": 1,
        "HISTORY_LT_126": 1,
    }
    assert lt_cov["history_buckets"] == {"<63": 1, "63-125": 0, "126-251": 1, ">=252": 12}
    assert lt_cov["fundamentals"] == {"fresh": 12, "stale": 1, "missing": 1}
    assert 0.0 < lt_cov["avg_data_completeness"] <= 1.0

    mb_cov = cov["multibagger"]
    assert mb_cov["evaluated"] == total
    assert mb_cov["admitted"] == 7
    assert mb_cov["rejected"] == 7
    assert mb_cov["rejection_reasons"] == {
        "OUTSIDE_MULTIBAGGER_BAND": 2,           # LT_LARGE, HIGH_PX
        "HISTORY_LT_252": 2,                     # LT_140, SHORT_40
        "FUNDAMENTALS_MISSING": 1,               # NO_FUND
        "FUNDAMENTALS_STALE": 1,                 # STALE_FUND
        "FUNDAMENTALS_INSUFFICIENT_PERIODS": 1,  # TWO_PERIOD
    }
    assert mb_cov["history_buckets"] == {"<63": 1, "63-125": 0, "126-251": 1, ">=252": 12}
    assert mb_cov["fundamentals"] == {"fresh": 12, "stale": 1, "missing": 1}
    assert 0.0 < mb_cov["avg_data_completeness"] <= 1.0

    # latest_horizon_coverage() persists cleanly
    with store.connect() as conn:
        assert sstore.latest_horizon_coverage(conn) == cov

    # GET /api/shortlist/coverage exposes horizon_coverage (localhost-guarded, read-only)
    app = FastAPI()
    app.include_router(shortlist_router(pipe, lambda: store, market, SimpleNamespace()))
    client = TestClient(app, base_url="http://127.0.0.1")
    resp = client.get("/api/shortlist/coverage")
    assert resp.status_code == 200
    assert resp.json()["horizon_coverage"] == cov
    assert client.get("/api/shortlist/coverage", headers={"origin": "http://evil.example"}).status_code == 403
    # GET /api/shortlist/telemetry preserves its existing contract keys
    tel = client.get("/api/shortlist/telemetry")
    assert tel.status_code == 200
    assert "horizon_coverage" not in tel.json()


def test_latest_horizon_coverage_safe_defaults():
    # Missing table
    c_empty = sqlite3.connect(":memory:")
    assert sstore.latest_horizon_coverage(c_empty) == {}

    # Empty table
    sstore.init(c_empty)
    assert sstore.latest_horizon_coverage(c_empty) == {}

    # Stats without horizon_coverage
    cid = sstore.open_cycle(c_empty, window="market", trigger="t", now=1)
    sstore.close_cycle(c_empty, cid, "COMPLETE", {"scanned": 10})
    assert sstore.latest_horizon_coverage(c_empty) == {}

    # Corrupt JSON stats
    c_empty.execute("INSERT INTO shortlist_cycles(id,window,trigger,started,state,cursor,stats) VALUES ('bad','w','t',9,'COMPLETE','{}','{oops')")
    assert sstore.latest_horizon_coverage(c_empty) == {}
