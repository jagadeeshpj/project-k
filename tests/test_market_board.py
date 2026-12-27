import json
from time import time

from backend.core import Store
from backend.lifecycle import SessionSettings, active_session, authorize, enqueue
from backend.market_board import board, company_findings
from backend.market_intelligence import rank_history, rank_quote
from backend.research import instrument_search
from backend.research_state import ResearchSettings, begin, control
from backend.upstox import UpstoxMarket


def test_catalog_search_supports_exchange_name_isin_and_official_alias():
    universe = {
        "ABC": {"instrument_key": "NSE_EQ|INE000A01001", "name": "Alpha Motor Works Limited",
                "trading_symbol": "ABC", "short_name": "Alpha Motors", "instrument_type": "EQ"},
        "BSE:ABC": {"instrument_key": "BSE_EQ|INE000A01001", "name": "Alpha Motor Works Limited",
                    "trading_symbol": "ABC", "short_name": "Alpha Motors", "instrument_type": "A"},
        "TRUNC": {"instrument_key": "NSE_EQ|INE100A01010", "name": "United Research Holdin", "instrument_type": "EQ"},
    }
    for query in ("ABC", "INE000A01001", "alpha motor works", "alpha motors"):
        assert instrument_search(universe, query)["total"] == 2
    result = instrument_search(universe, "BSE:ABC")["rows"]
    assert [(row["symbol"], row["instrument_type"]) for row in result] == [("BSE:ABC", "A")]
    assert instrument_search(universe, "United Research Holdings Limited")["rows"][0]["symbol"] == "TRUNC"


def test_board_ranks_beyond_subscription_count_and_tracks_real_ai_completion(tmp_path):
    store = Store(tmp_path / "board.db")
    identifier = begin(store, ResearchSettings(mode="historical_screen"))
    market = UpstoxMarket()
    market.subscribed = {f"ABC{index}" for index in range(300)}
    now = int(time())
    with store.connect() as conn:
        conn.execute("UPDATE research_runs SET calendar=? WHERE id=?", (json.dumps({"NSE": {"reference_date": "2026-12-04"}}), identifier))
        conn.executemany("INSERT INTO historical_screen VALUES(?,?,?,?,?,?,?,?,?)", (
            (identifier, f"ABC{index}", f"NSE_EQ|{index}", f"Example company {index}", "RANKED", now, 70,
             json.dumps({"close": 100, "median_daily_turnover": 3000 + index, "daily_change_pct": index/100,
                         "return_pct": 20, "trend_distance_pct": 15, "bar_volatility_pct": 1}), None)
            for index in range(420)))
        conn.execute("INSERT INTO historical_screen VALUES(?,?,?,?,?,?,?,?,?)",
                     (identifier, "QUEUE", "NSE_EQ|QUEUE", "Pending", "QUEUED", None, None, None, None))
    listing = board(store, market, "preliminary", "", "BOTH", 0, 30)
    assert listing["rows"][0]["symbol"] == "ABC419"
    assert listing["rows"][0]["technical"] != 70
    assert listing["rows"][0]["freshness"] == "HISTORICAL"
    assert listing["total"] == 420 and listing["coverage"]["eligible"] == 421
    assert listing["coverage"]["subscriptions"] == 300
    assert listing["coverage"]["ai_complete"] == 0
    assert board(store, market, "all", "", "BOTH", 390, 30)["rows"][-1]["symbol"] == "ABC0"
    assert board(store, market, "reviewed", "", "BOTH", 0, 30)["total"] == 0
    reports = [{"agent": role, "state": "APPROVE", "objections": [], "model": "verified-fixture"}
               for role in ["Momentum", "News", "Fundamental Research", "Quantitative", "Critical Review"]]
    with store.connect() as conn:
        conn.execute("INSERT INTO historical_findings(run_id,symbol,started,completed,state,reports,evidence,summary) VALUES(?,?,?,?,?,?,?,?)",
                     (identifier, "ABC319", now-10, now, "COMPLETE", json.dumps(reports), json.dumps({"market": {"source": "fixture"}}), "Provisional research"))
    review = board(store, market, "reviewed", "", "BOTH", 0, 30)
    assert review["rows"][0]["symbol"] == "ABC319" and review["rows"][0]["support"] == 5
    assert company_findings(store, "ABC319")["historical"][0]["reports"][0]["model"] == "verified-fixture"
    assert board(store, market, "approved", "", "BOTH", 0, 30)["total"] == 0
    control(store, identifier, "stop")
    newer = begin(store, ResearchSettings(mode="historical_screen"))
    with store.connect() as conn:
        conn.execute("UPDATE research_runs SET calendar=(SELECT calendar FROM research_runs WHERE id=?) WHERE id=?", (identifier, newer))
        conn.execute("INSERT INTO historical_screen VALUES(?,?,?,?,?,?,?,?,?)",
                     (newer, "ABC0", "NSE_EQ|0", "Example company 0", "UNAVAILABLE", None, None, None, "Data missing"))
    control(store, newer, "stop")
    assert board(store, market, "all", "", "BOTH", 0, 30)["coverage"]["attempted"] == 420


def test_stale_observations_cannot_join_preliminary_rank(tmp_path):
    store = Store(tmp_path / "board.db")
    market = UpstoxMarket()
    now = int(time())
    identifier = authorize(store, SessionSettings(), now + 7200)
    market.segments["NSE_EQ"] = "NORMAL_OPEN"
    with store.connect() as conn:
        conn.execute("INSERT INTO session_scan_state VALUES(?,2,'[]',1,'MIXED',?)", (identifier, now))
        sample = {"trade_time": now, "change_pct": 3.4, "turnover": 80_000_000, "spread": .0008, "price": 195}
        conn.execute("INSERT INTO market_observations VALUES(?,?,?,NULL,?)", (identifier, "FRESH", now, json.dumps(sample)))
        conn.execute("INSERT INTO market_observations VALUES(?,?,?,NULL,?)",
                     (identifier, "STALE", now, json.dumps({**sample, "trade_time": now-500, "change_pct": 22})))
    assert rank_quote({**sample, "change_pct": 4}, "MIXED") < rank_quote({**sample, "change_pct": 8}, "MIXED") < 100
    history = {"return_pct": 20, "trend_distance_pct": 20, "median_daily_turnover": 800_000_000, "bar_volatility_pct": 1}
    assert rank_history(history) < rank_history({**history, "return_pct": 30}) < 100
    results = board(store, market, "preliminary", "", "BOTH", 0, 30)
    assert [row["symbol"] for row in results["rows"]] == ["FRESH"]
    assert results["coverage"]["scanned"] == 2
    old = board(store, market, "all", "STALE", "BOTH", 0, 30)["rows"][0]
    assert old["freshness"] == "LAST_OBSERVED" and old["technical"] is None


def test_approved_opportunities_require_five_distinct_votes_fresh_validation_and_composite_order(tmp_path):
    store = Store(tmp_path / "desk.db")
    market = UpstoxMarket()
    market.segments["NSE_EQ"] = "NORMAL_OPEN"
    now = int(time())
    session = authorize(store, SessionSettings(mode="paper"), now + 7200)
    roles = ["Momentum", "News", "Fundamental Research", "Quantitative", "Critical Review"]
    case = [("LOW", 82, roles, now), ("HIGH", 96, roles, now), ("EXPIRED", 100, roles, now - 30),
            ("DUPLICATE", 99, [*roles[:4], roles[0]], now)]
    with store.connect() as conn:
        conn.execute("INSERT INTO session_scan_state VALUES(?,4,'[]',1,'MIXED',?)", (session, now))
    for symbol, rating, reviewers, checked in case:
        quote = {"trade_time": now, "change_pct": 2.2, "turnover": 80000000, "spread": 0.001, "price": 100}
        enqueue(store, active_session(store), {"symbol": symbol, "price": 100}, now=now)
        with store.connect() as conn:
            conn.execute("INSERT INTO market_observations VALUES(?,?,?,NULL,?)", (session, symbol, now, json.dumps(quote)))
            identifier = conn.execute("SELECT id FROM opportunity_records WHERE symbol=?", (symbol,)).fetchone()[0]
            reports = [{"agent": role, "source": "fixture", "verdict": "BUY", "objections": []} for role in reviewers]
            cursor = conn.execute("INSERT INTO decisions(symbol,score,action,reports,created_at) VALUES(?,?,'BUY',?,datetime('now'))",
                                  (symbol, rating, json.dumps(reports)))
            conn.execute("INSERT INTO research_decisions VALUES(?,?)", (identifier, cursor.lastrowid))
            conn.execute("UPDATE opportunity_records SET state='VALIDATED', completed=?,execution_check_at=? WHERE id=?",
                         (now, checked, identifier))
    rows = board(store, market, "approved", "", "BOTH", 0, 10)["rows"]
    assert [(row["symbol"], row["stage"]) for row in rows] == [("HIGH", "Paper eligible"), ("LOW", "Paper eligible")]


def test_row_outcome_classifies_rejected_before_last_observed_and_preserves_insufficient():
    from backend.market_board import _row_outcome

    assert _row_outcome({"freshness": "LAST_OBSERVED", "review_state": "REJECTED", "risk_state": "BLOCKED"}) == "REJECTED"
    assert _row_outcome({"freshness": "LAST_OBSERVED", "review_state": "HELD", "risk_state": "REVIEW_REQUIRED"}) == "REJECTED"
    assert _row_outcome({"freshness": "LAST_OBSERVED", "review_state": "DISCOVERED", "risk_state": "REVIEW_REQUIRED"}) == "INSUFFICIENT_DATA"
    assert _row_outcome({"freshness": "LAST_OBSERVED", "review_state": "INCOMPLETE", "risk_state": "BLOCKED"}) == "INSUFFICIENT_DATA"
    assert _row_outcome({"freshness": "UNAVAILABLE", "review_state": "REJECTED", "risk_state": "BLOCKED"}) == "INSUFFICIENT_DATA"


def test_historical_board_includes_stored_sector_only(tmp_path):
    store = Store(tmp_path / "sector.db")
    identifier = begin(store, ResearchSettings(mode="historical_screen"))
    market = UpstoxMarket()
    now = int(time())
    with store.connect() as conn:
        conn.execute("UPDATE research_runs SET calendar=? WHERE id=?", (json.dumps({"NSE": {"reference_date": "2026-12-04"}}), identifier))
        conn.execute("INSERT INTO instrument_sectors(instrument_key,sector,updated_at) VALUES ('NSE_EQ|1','Information Technology',?)", (now,))
        conn.execute("INSERT INTO historical_screen VALUES(?,?,?,?,?,?,?,?,?)",
                     (identifier, "INFY", "NSE_EQ|1", "Infosys", "RANKED", now, 70,
                      json.dumps({"close": 100, "median_daily_turnover": 5000000, "daily_change_pct": 1.0,
                                  "return_pct": 10, "trend_distance_pct": 5, "bar_volatility_pct": 1}), None))
        conn.execute("INSERT INTO historical_screen VALUES(?,?,?,?,?,?,?,?,?)",
                     (identifier, "NOSEC", "NSE_EQ|2", "No Sector Co", "RANKED", now, 65,
                      json.dumps({"close": 100, "median_daily_turnover": 5000000, "daily_change_pct": 0.5,
                                  "return_pct": 5, "trend_distance_pct": 2, "bar_volatility_pct": 1}), None))
    rows = {r["symbol"]: r for r in board(store, market, "preliminary", "", "BOTH", 0, 10)["rows"]}
    assert rows["INFY"]["sector"] == "Information Technology"
    assert rows["NOSEC"]["sector"] is None
