"""Unit tests confirming strict NSE / BSE / BOTH exchange-scoped API loading & screening."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
from time import time

from fastapi.testclient import TestClient

from backend import app as server
from backend.core import Store
from backend.discovery_policy import active_exchange, policy_for, synchronize
from backend.fast_path import FastPathEngine, InstrumentState
from backend.market_intelligence import MarketDiscovery
from backend.shortlist_pipeline import default_universe
from backend.upstox import MarketSettings


def _store(tmp_path: Path) -> Store:
    s = Store(str(tmp_path / "exchange_scope.sqlite"))
    s.init()
    return s


class _TrackingMarket:
    def __init__(self):
        self.calls: list[str] = []
        self.catalog = {}

    def instrument_catalog(self, settings, *, all_exchanges=False):
        exchanges = ("NSE", "BSE") if all_exchanges or settings.exchange == "BOTH" else (settings.exchange,)
        out = {}
        for ex in exchanges:
            self.calls.append(ex)
            sym = "INFY" if ex == "NSE" else "BSE:TCS"
            key = f"{ex}_EQ|INE00{'9' if ex == 'NSE' else '1'}A01021"
            out[sym] = {
                "instrument_key": key,
                "segment": f"{ex}_EQ",
                "trading_symbol": sym.removeprefix("BSE:"),
                "autonomous_eligible": True,
                "sector": "IT",
            }
        self.catalog = out
        return out


def test_discovery_refresh_catalog_fetches_only_selected_exchange(tmp_path):
    store = _store(tmp_path)
    market = _TrackingMarket()
    disc = MarketDiscovery(market)
    settings = MarketSettings()

    # 1. BOTH fetches both NSE and BSE
    store.set_setting("exchange_focus", "BOTH")
    asyncio.run(disc.refresh_catalog(store, settings))
    assert market.calls == ["NSE", "BSE"]

    # 2. Switch to NSE: only NSE is fetched, and cached BSE row remains active
    market.calls.clear()
    store.set_setting("exchange_focus", "NSE")
    asyncio.run(disc.refresh_catalog(store, settings))
    assert market.calls == ["NSE"]
    with store.connect() as conn:
        active_ex = {r[0] for r in conn.execute("SELECT exchange FROM discovery_catalog WHERE active=1")}
    assert active_ex == {"NSE", "BSE"}

    # 3. Switch to BSE: only BSE is fetched
    market.calls.clear()
    store.set_setting("exchange_focus", "BSE")
    asyncio.run(disc.refresh_catalog(store, settings))
    assert market.calls == ["BSE"]


def test_shortlist_default_universe_filters_exchange_but_keeps_held_positions(tmp_path):
    store = _store(tmp_path)
    with store.connect() as conn:
        synchronize(conn, {
            "INFY": {"instrument_key": "NSE_EQ|INE009A01021", "autonomous_eligible": True},
            "TCS": {"instrument_key": "NSE_EQ|INE467B01029", "autonomous_eligible": True},
            "BSE:HELD": {"instrument_key": "BSE_EQ|INE001A01011", "autonomous_eligible": True},
            "BSE:OTHER": {"instrument_key": "BSE_EQ|INE002A01012", "autonomous_eligible": True},
        }, "2026-12-27")
        conn.execute(
            "INSERT INTO positions(symbol, quantity, average_price, cost_paise, updated_at) VALUES ('BSE:HELD', 2, 100.0, 20000, ?)",
            (datetime.now(timezone.utc).isoformat(),),
        )

    store.set_setting("exchange_focus", "NSE")
    syms_nse = {u["symbol"] for u in default_universe(store)}
    assert syms_nse == {"INFY", "TCS", "BSE:HELD"}  # held BSE position retained, BSE:OTHER skipped!

    store.set_setting("exchange_focus", "BSE")
    syms_bse = {u["symbol"] for u in default_universe(store)}
    assert syms_bse == {"BSE:HELD", "BSE:OTHER"}

    store.set_setting("exchange_focus", "BOTH")
    syms_both = {u["symbol"] for u in default_universe(store)}
    assert syms_both == {"INFY", "TCS", "BSE:HELD", "BSE:OTHER"}


def test_fast_path_screen_universe_filters_by_exchange():
    fp = FastPathEngine()
    now = time()
    for key, sym, seg, chg in [
        ("NSE_EQ|INE1", "INFY", "NSE_EQ", 2.0),
        ("BSE_EQ|INE2", "BSE:TCS", "BSE_EQ", 4.0),
    ]:
        st = InstrumentState(instrument_key=key, symbol=sym, segment=seg)
        st.price = 1000.0
        st.change_pct = chg
        st.received_at = now
        fp.states[key] = st

    res_nse = fp.screen_universe(exchange="NSE", now=now)
    assert res_nse["exchange"] == "NSE"
    assert res_nse["scanned"] == 1
    assert [c["symbol"] for c in res_nse["candidates"]] == ["INFY"]

    res_bse = fp.screen_universe(exchange="BSE", now=now)
    assert res_bse["exchange"] == "BSE"
    assert res_bse["scanned"] == 1
    assert [c["symbol"] for c in res_bse["candidates"]] == ["BSE:TCS"]

    res_both = fp.screen_universe(exchange="BOTH", now=now)
    assert res_both["exchange"] == "BOTH"
    assert res_both["scanned"] == 2
    assert len(res_both["candidates"]) == 2


def test_put_exchange_endpoint_syncs_all_layers_and_wakes(tmp_path, monkeypatch):
    store = _store(tmp_path)
    monkeypatch.setattr(server, "store", store)
    store.set_setting("upstox_market", MarketSettings(exchange="BOTH").model_dump_json())
    client = TestClient(server.app, base_url="http://localhost")

    r = client.put("/api/research/exchange?exchange=NSE")
    assert r.status_code == 200
    assert r.json() == {"exchange": "NSE"}

    g = client.get("/api/research/exchange")
    assert g.status_code == 200
    assert g.json() == {"exchange": "NSE"}

    with store.connect() as conn:
        assert active_exchange(conn) == "NSE"
        assert policy_for(conn).exchange == "NSE"
        up_raw = conn.execute("SELECT value FROM settings WHERE key='upstox_market'").fetchone()[0]
        assert json.loads(up_raw)["exchange"] == "NSE"

    scr = client.get("/api/fast-path/screen?limit=5")
    assert scr.status_code == 200
    assert scr.json()["exchange"] == "NSE"
