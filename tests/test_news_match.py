import time

from backend.news_match import build_index, match

L = {
    "ITC": {"name": "ITC Limited", "isin": "INE154A01025", "exchange": "NSE"},
    "BEL": {"name": "Bharat Electronics Limited", "isin": "INE263A01024", "exchange": "NSE"},
    "IDEA": {"name": "Vodafone Idea Limited", "isin": "INE669E01016", "exchange": "NSE"},
    "RELIANCE": {"name": "Reliance Industries Limited", "isin": "INE002A01018", "exchange": "NSE"},
    "TCS": {"name": "Tata Consultancy Services Limited", "isin": "INE467B01029", "exchange": "NSE"},
    "ETERNAL": {"name": "Eternal Limited", "isin": "INE758T01015", "exchange": "NSE"},
    "BSE:RELIANCE": {"name": "Reliance Industries Ltd", "isin": "INE002A01018", "exchange": "BSE", "bse_code": "500325"},
    "BSE:KANSAINER": {"name": "Kansai Nerolac Paints Ltd", "isin": "INE531A01024", "exchange": "BSE", "bse_code": "500165"},
}
IDX = build_index(L)


def syms(title, extra=None):
    return [s for s, _ in match(IDX, title, extra or {})]


def test_name_match_whole_word():
    assert syms("Reliance Industries posts record profit") == ["RELIANCE"]
    assert syms("Tata Consultancy Services wins deal") == ["TCS"]
    assert syms("Unrelated headline about weather") == []


def test_short_ticker_needs_name():
    assert syms("Switch to ethanol blending boosts sugar stocks") == []
    assert syms("ITC Ltd results beat estimates") == ["ITC"]
    assert syms("BEL shares jump on order win") == []  # 3-char ticker alone is not enough
    assert syms("Bharat Electronics bags order") == ["BEL"]
    assert syms("IDEA shares surge") == ["IDEA"]  # 4+ char uppercase ticker is enough
    assert syms("what an idea for the budget") == []  # lowercase never a ticker


def test_stoplist_common_words():
    assert syms("Eternal vigilance is the price of freedom") == []


def test_two_companies_one_story():
    assert sorted(syms("ITC and Reliance Industries lead Sensex gains")) == ["ITC", "RELIANCE"]


def test_bse_scrip_code_maps():
    assert match(IDX, "Board meeting outcome", {"scrip_code": "500165"}) == [("BSE:KANSAINER", "INE531A01024")]
    assert match(IDX, "x", {"scrip_code": 500165}) == [("BSE:KANSAINER", "INE531A01024")]
    assert match(IDX, "x", {"scrip_code": "999999"}) == []


def test_same_isin_prefers_nse():
    assert match(IDX, "Reliance Industries news", {"scrip_code": "500325"}) == [("RELIANCE", "INE002A01018")]


def test_instruments_master_shape():
    # rows as produced by upstox.instrument_catalog: no exchange/isin keys
    idx = build_index({"BSE:ACME": {"name": "Acme Corp Ltd", "trading_symbol": "ACME", "segment": "BSE_EQ",
                                    "instrument_key": "BSE_EQ|INE000A01010", "exchange_token": "512345"}})
    assert match(idx, "Acme Corp wins", {}) == [("BSE:ACME", "INE000A01010")]
    assert match(idx, "x", {"scrip_code": "512345"}) == [("BSE:ACME", "INE000A01010")]


def test_index_handles_5000_listings_under_1s():
    big = {f"SYM{i}": {"name": f"Company{i} Limited", "isin": f"INE{i:09d}", "exchange": "NSE"} for i in range(5000)}
    t = time.perf_counter()
    idx = build_index(big)
    for _ in range(200):
        match(idx, "Company77 and Company4999 report results today", {})
    assert time.perf_counter() - t < 1
    assert sorted(s for s, _ in match(idx, "Company77 and Company4999 report", {})) == ["SYM4999", "SYM77"]
