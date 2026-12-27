"""Unified Order Flow + Order Block orchestration service for NEXUS PRO.

Reuses existing UpstoxMarket quotes, depth, WebSocket tick listener, and SQLite
candle_cache_bars. Never issues per-symbol REST storms, never creates duplicate
OAuth/WebSocket connections, and never places orders.
"""

from __future__ import annotations

from datetime import datetime
import logging
import threading
from time import time

log = logging.getLogger(__name__)

from backend.core import INSTRUMENTS
from backend.lifecycle import IST
from backend.order_blocks import detect_order_blocks
from backend.order_flow_alerts import evaluate_alerts_for_symbol, persist_alerts
from backend.order_flow_backtest import run_order_flow_backtest
from backend.order_flow_engine import (
    AggressorTape,
    NeutralBands,
    build_volume_profile,
    compute_order_book_imbalance,
    evaluate_five_checks,
    rupee_flow_crore,
    score_universe_flow,
)
from backend.order_flow_ranking import rank_setups
from backend.order_flow_store import (
    acknowledge_alert,
    edge_summary,
    init as init_tables,
    list_alerts,
    list_backtests,
    save_backtest,
    save_snapshot,
)
from backend.terminal import candles as fixture_candles

# Liquid NSE F&O focus universe (matched dynamically against catalog/cache; never fabricated)
NSE_FNO_FOCUS = (
    "RELIANCE", "TCS", "INFY", "HDFCBANK", "ICICIBANK", "SBIN", "AXISBANK", "KOTAKBANK",
    "LT", "ITC", "BHARTIARTL", "BAJFINANCE", "ASIANPAINT", "MARUTI", "SUNPHARMA",
    "TITAN", "ULTRATECH", "NTPC", "POWERGRID", "HCLTECH", "WIPRO", "TECHM", "TATAMOTORS",
    "TATASTEEL", "JSWSTEEL", "HINDALCO", "ONGC", "COALINDIA", "ADANIENT", "ADANIPORTS",
    "BAJAJFINSV", "NESTLEIND", "DRREDDY", "CIPLA", "APOLLOHOSP", "DIVISLAB", "HEROMOTOCO",
    "EICHERMOT", "M&M", "INDUSINDBK", "GRASIM", "BPCL", "BRITANNIA", "HDFCLIFE", "SBILIFE",
    "SHRIRAMFIN", "TRENT", "BEL", "HAL", "VEDL", "ZOMATO", "ETERNAL", "INDIGO", "DLF",
    "TATAPOWER", "BANKBARODA", "PNB", "CANBK", "REC", "PFC", "BHEL", "GAIL", "IOC",
)

INTERVAL_SECONDS = {"1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "1d": 86400}


class OrderFlowService:
    def __init__(self, current_store, market, fixture_mode, *, cache_ttl: float = 15.0):
        self._current_store = current_store
        self._market = market
        self._fixture_mode = fixture_mode
        self._cache_ttl = cache_ttl
        self.tape = AggressorTape()
        self._lock = threading.RLock()
        self._last_snapshot: dict | None = None
        self._last_built_at: float = 0.0
        self._prev_by_symbol: dict[str, dict] = {}
        self._last_alerts_eval: float = 0.0
        if market is not None and hasattr(market, "tick_listeners"):
            market.tick_listeners.append(self.tape.on_tick)

    def _universe(self, store) -> list[str]:
        if self._fixture_mode():
            return list(INSTRUMENTS.keys())
        seen = set()
        out = []
        with self._market.lock:
            catalog = self._market.catalog
            quotes = self._market.quotes
        for sym in NSE_FNO_FOCUS:
            if sym in quotes or sym in catalog:
                out.append(sym)
                seen.add(sym)
        # Include cached intraday symbols and any actively held symbols not already present
        with store.connect() as conn:
            try:
                for (key,) in conn.execute(
                    "SELECT DISTINCT instrument_key FROM candle_cache_bars WHERE interval IN ('5m','15m','1h') LIMIT 60"
                ):
                    sym = self._key_to_symbol(key)
                    if sym and sym not in seen:
                        out.append(sym)
                        seen.add(sym)
            except Exception as exc:  # noqa: BLE001
                log.warning("candle_cache_bars lookup failed for order flow universe: %s", exc)
            if not out:
                for sym in list(NSE_FNO_FOCUS[:25]):
                    if sym not in seen:
                        out.append(sym)
                        seen.add(sym)
        return out[:65]

    def _key_to_symbol(self, key: str) -> str | None:
        if not key:
            return None
        if "|" not in key:
            return key
        with self._market.lock:
            for sym, row in self._market.catalog.items():
                if row.get("instrument_key") == key:
                    return sym
        return None

    def _load_bars(self, store, symbol: str, interval: str = "5m", limit: int = 160) -> tuple[list[dict], str, int]:
        """Load cached bars without issuing REST requests. Falls back cleanly to 1h -> 1d."""
        if self._fixture_mode():
            sym = symbol if symbol in INSTRUMENTS else "INFY"
            bars = fixture_candles(sym, interval if interval in ("1m", "5m", "15m", "30m") else "5m")
            return bars[-limit:], "SIMULATED", INTERVAL_SECONDS.get(interval, 300)

        with self._market.lock:
            cat = self._market.catalog.get(symbol) or {}
            q = self._market.quotes.get(symbol) or {}
        keys = [k for k in (q.get("instrument_key"), cat.get("instrument_key"), symbol) if k]
        order = [interval, "5m", "15m", "1h", "1d"]
        dedup_order = []
        for iv in order:
            if iv not in dedup_order:
                dedup_order.append(iv)

        with store.connect() as conn:
            for iv in dedup_order:
                for k in keys:
                    rows = conn.execute(
                        """SELECT time, open, high, low, close, volume
                           FROM candle_cache_bars
                           WHERE instrument_key=? AND interval=?
                           ORDER BY time DESC LIMIT ?""",
                        (k, iv, limit),
                    ).fetchall()
                    if len(rows) >= 10:
                        bars = [dict(r) for r in reversed(rows)]
                        src = "HISTORICAL_CACHE" if iv == "1d" else f"HISTORICAL_{iv.upper()}"
                        return bars, src, INTERVAL_SECONDS.get(iv, 300)
        return [], "UNAVAILABLE", INTERVAL_SECONDS.get(interval, 300)

    def _build_symbol_item(
        self,
        store,
        symbol: str,
        quotes: dict,
        *,
        interval: str = "5m",
        bands: NeutralBands | None = None,
        now: float | None = None,
        include_excluded_blocks: bool = False,
    ) -> dict:
        now = time() if now is None else now
        fixture = self._fixture_mode()
        tick = quotes.get(symbol)
        if not tick and fixture and symbol in INSTRUMENTS:
            base = INSTRUMENTS[symbol]
            tick = {
                "price": float(base["price"]),
                "change_pct": float(base["change_pct"]),
                "volume": 150_000,
                "trade_time": now - 5,
                "received_at": now,
                "source": "SIMULATED",
                "depth": ((base["price"] - 0.5, 420, base["price"] + 0.5, 310),
                          (base["price"] - 1.0, 680, base["price"] + 1.0, 540)),
                "segment": "NSE_EQ",
            }

        bars, bar_src, iv_sec = self._load_bars(store, symbol, interval=interval)
        tape_snap = self.tape.snapshot(symbol)
        profile = build_volume_profile(bars, tape_snapshot=tape_snap)

        ltp = tick.get("price") if isinstance(tick, dict) else None
        if ltp is None and bars:
            ltp = float(bars[-1]["close"])
        chg_pct = tick.get("change_pct") if isinstance(tick, dict) else None
        if chg_pct is None and len(bars) >= 2 and float(bars[-2]["close"]) > 0:
            chg_pct = round((float(bars[-1]["close"]) / float(bars[-2]["close"]) - 1.0) * 100.0, 2)

        # Data source honesty
        if fixture:
            data_source = "SIMULATED"
            age_s = 0.0
            as_of = int(now)
        elif tick and tick.get("source") == "LIVE":
            data_source = "LIVE"
            tt = tick.get("trade_time") or now
            age_s = round(max(0.0, now - float(tt)), 1)
            as_of = int(tt)
        elif bars:
            data_source = bar_src
            bt = float(bars[-1]["time"])
            age_s = round(max(0.0, now - bt), 1)
            as_of = int(bt)
        elif tick:
            data_source = "STALE"
            tt = tick.get("trade_time") or now
            age_s = round(max(0.0, now - float(tt)), 1)
            as_of = int(tt)
        else:
            data_source = "UNAVAILABLE"
            age_s = None
            as_of = None

        ob_data = detect_order_blocks(
            bars,
            interval_seconds=iv_sec,
            now=now if not fixture else float(bars[-1]["time"]) + iv_sec if bars else now,
            current_price=ltp,
            vwap=profile.get("vwap"),
            data_status=data_source,
            enforce_distance_cap=True,
        )

        # Choose trade-side Buy% & CVD honestly (NEVER from resting book!)
        if tape_snap["buy_pct"] is not None:
            buy_pct = tape_snap["buy_pct"]
            buy_pct_source = tape_snap["buy_pct_source"]
            cvd = tape_snap["cvd"]
            cvd_source = "LIVE_TAPE"
        elif profile["source"] == "CANDLE_PROFILE" and profile["total_volume"] > 0:
            buy_pct = round(100.0 * profile["buy_volume"] / profile["classified_volume"], 2) if profile["classified_volume"] > 0 else None
            buy_pct_source = "CANDLE_PROXY" if buy_pct is not None else "UNAVAILABLE"
            cvd = round(profile["buy_volume"] - profile["sell_volume"], 2)
            cvd_source = "CANDLE_PROXY"
        else:
            buy_pct = None
            buy_pct_source = tape_snap["buy_pct_source"]
            cvd = None
            cvd_source = "UNAVAILABLE"

        imb_info = compute_order_book_imbalance(
            tick.get("depth") if isinstance(tick, dict) else None,
            ltp=ltp,
        )

        checks = evaluate_five_checks(
            ltp=ltp,
            vwap=profile.get("vwap"),
            poc=profile.get("poc"),
            buy_pct=buy_pct,
            buy_pct_source=buy_pct_source,
            cvd=cvd,
            imbalance_pct=imb_info.get("imbalance_pct"),
            bands=bands,
            vwap_source=profile["source"],
            poc_source=profile["source"],
            cvd_source=cvd_source,
            imb_source=imb_info["source"],
        )

        # Best active OB aligned with flow direction (or highest quality active OB if neutral)
        direction = checks["direction"]
        aligned_obs = [b for b in ob_data["active"] if b["side"] == direction] if direction in ("BULL", "BEAR") else ob_data["active"]
        best_ob = aligned_obs[0] if aligned_obs else (ob_data["active"][0] if ob_data["active"] else None)

        vwap_val = profile.get("vwap")
        vwap_pct = round((ltp - vwap_val) / vwap_val * 100.0, 3) if ltp and vwap_val and vwap_val > 0 else None
        atr_pct = round(ob_data["atr"] / ltp * 100.0, 3) if ltp and ob_data["atr"] and ltp > 0 else None

        item = {
            "symbol": symbol,
            "exchange": "BSE" if symbol.startswith("BSE:") else "NSE",
            "ltp": round(float(ltp), 2) if ltp is not None else None,
            "change_pct": round(float(chg_pct), 2) if chg_pct is not None else None,
            "data_source": data_source,
            "data_age_seconds": age_s,
            "as_of": as_of,
            "vwap": round(float(vwap_val), 2) if vwap_val is not None else None,
            "vwap_pct": vwap_pct,
            "poc": round(float(profile["poc"]), 2) if profile.get("poc") is not None else None,
            "vah": round(float(profile["vah"]), 2) if profile.get("vah") is not None else None,
            "val": round(float(profile["val"]), 2) if profile.get("val") is not None else None,
            "profile_source": profile["source"],
            "coverage_pct": profile["coverage_pct"],
            "buy_pct": buy_pct,
            "buy_pct_source": buy_pct_source,
            "cvd": cvd,
            "cvd_source": cvd_source,
            "rupee_flow_cr": rupee_flow_crore(cvd, ltp),
            "imbalance_pct": imb_info["imbalance_pct"],
            "imbalance_source": imb_info["source"],
            "book_buy_pct_display_only": imb_info["book_buy_pct_display_only"],
            "spread_bps": imb_info["spread_bps"],
            "liquidity_score": imb_info["liquidity_score"],
            "atr": ob_data["atr"],
            "atr_pct": atr_pct,
            "sample_count": tape_snap["sample_count"],
            "confidence": tape_snap["confidence"] if tape_snap["sample_count"] > 0 else (0.5 if bars else 0.0),
            "best_ob": best_ob,
            "active_blocks": ob_data["active"],
            "ignored_forming_bar": ob_data["ignored_forming_bar"],
            "closed_bar_count": ob_data["closed_bar_count"],
            **checks,
        }
        if include_excluded_blocks:
            item["excluded_blocks"] = ob_data["excluded"]
        return item

    def compute_universe_snapshot(
        self,
        *,
        mode: str = "best_setup",
        interval: str = "5m",
        force: bool = False,
        allow_historical: bool = True,
        persist_live: bool = True,
    ) -> dict:
        now = time()
        with self._lock:
            if not force and self._last_snapshot and (now - self._last_built_at) < self._cache_ttl:
                # Re-rank cached universe without recomputing indicators
                ranked = rank_setups(
                    self._last_snapshot["items"],
                    mode=mode if mode in ("strongest_flow", "best_setup", "momentum_flow") else "best_setup",
                    allow_historical=allow_historical,
                )
                return {**self._last_snapshot["meta"], **ranked}

        store = self._current_store()
        quotes, q_overall = self._market.quote_snapshot() if not self._fixture_mode() else ({}, "SIMULATED")
        universe = self._universe(store)
        raw_items = [
            self._build_symbol_item(store, sym, quotes, interval=interval, now=now, include_excluded_blocks=True)
            for sym in universe
        ]
        scored = score_universe_flow(raw_items)
        all_scored = [*scored["bullish"], *scored["bearish"], *scored["neutral"]]

        # Evaluate smart alerts & persist live snapshots
        new_alerts = []
        with store.connect() as conn:
            init_tables(conn)
            for it in all_scored:
                prev = self._prev_by_symbol.get(it["symbol"])
                cands = evaluate_alerts_for_symbol(it, prev, excluded_blocks=it.get("excluded_blocks"), now=int(now))
                if cands:
                    new_alerts.extend(persist_alerts(conn, cands, cooldown_seconds=300, now=int(now)))
                if persist_live and it.get("data_source") == "LIVE":
                    save_snapshot(conn, {k: v for k, v in it.items() if k != "excluded_blocks"}, ts=int(now))
                self._prev_by_symbol[it["symbol"]] = {
                    "ltp": it.get("ltp"), "vwap": it.get("vwap"), "poc": it.get("poc"),
                    "cvd": it.get("cvd"), "liquidity_score": it.get("liquidity_score"),
                }

        meta = {
            "built_at": int(now),
            "universe_scope": "NSE F&O Focus",
            "universe_size": len(universe),
            "quote_overall": "SIMULATED" if self._fixture_mode() else q_overall,
            "interval": interval,
            "norms": scored["norms"],
            "new_alerts_count": len(new_alerts),
            "real_broker_order_available": False,
        }
        with self._lock:
            self._last_snapshot = {"items": all_scored, "meta": meta}
            self._last_built_at = now

        ranked = rank_setups(
            all_scored,
            mode=mode if mode in ("strongest_flow", "best_setup", "momentum_flow") else "best_setup",
            allow_historical=allow_historical,
        )
        return {**meta, **ranked}

    def volume_profile_for(self, symbol: str, *, interval: str = "5m") -> dict:
        sym = symbol.strip().upper()
        store = self._current_store()
        bars, bar_src, iv_sec = self._load_bars(store, sym, interval=interval, limit=200)
        tape_snap = self.tape.snapshot(sym)
        profile = build_volume_profile(bars, tape_snapshot=tape_snap)
        quotes, _ = self._market.quote_snapshot([sym]) if not self._fixture_mode() else ({}, "SIMULATED")
        tick = quotes.get(sym)
        ltp = tick.get("price") if tick else (float(bars[-1]["close"]) if bars else None)
        ob = detect_order_blocks(bars, interval_seconds=iv_sec, current_price=ltp, vwap=profile.get("vwap"), data_status=bar_src)
        return {
            "symbol": sym,
            "exchange": "BSE" if sym.startswith("BSE:") else "NSE",
            "interval": interval,
            "bar_source": bar_src,
            "ltp": round(float(ltp), 2) if ltp is not None else None,
            "profile": profile,
            "tape": {k: v for k, v in tape_snap.items() if k != "vap_bins"},
            "order_blocks": ob,
            "bars": bars[-80:],
        }

    def order_blocks_view(self, *, interval: str = "5m") -> dict:
        snap = self.compute_universe_snapshot(mode="best_setup", interval=interval, allow_historical=True)
        all_items = [*snap["bullish"], *snap["bearish"], *snap["neutral"]]
        active_rows = []
        excluded_rows = []
        for it in all_items:
            for blk in it.get("active_blocks") or []:
                active_rows.append({"symbol": it["symbol"], "exchange": it["exchange"], "ltp": it["ltp"],
                                    "flow_strength": it.get("flow_strength"), "confluence": it.get("confluence"), **blk})
            for blk in it.get("excluded_blocks") or []:
                excluded_rows.append({"symbol": it["symbol"], "exchange": it["exchange"], "ltp": it["ltp"], **blk})
        active_rows.sort(key=lambda b: ({"IN_ZONE": 3, "RETESTED_HELD": 2, "UNTESTED": 1}.get(b["status"], 0), b["quality_score"], -b["distance_pct"]), reverse=True)
        excluded_rows.sort(key=lambda b: b.get("formed_at") or 0, reverse=True)
        return {
            "built_at": snap["built_at"],
            "universe_scope": snap["universe_scope"],
            "quote_overall": snap["quote_overall"],
            "active": active_rows[:120],
            "excluded": excluded_rows[:80],
            "counts": {"active": len(active_rows), "excluded": len(excluded_rows)},
            "eligibility_note": snap["eligibility_note"],
        }

    def alerts_view(self, *, unacked_only: bool = False, limit: int = 80) -> dict:
        store = self._current_store()
        with store.connect() as conn:
            return {"alerts": list_alerts(conn, unacked_only=unacked_only, limit=limit)}

    def ack_alert(self, alert_id: str) -> dict | None:
        store = self._current_store()
        with store.connect() as conn:
            return acknowledge_alert(conn, alert_id)

    def edge_view(self, *, days: int = 30) -> dict:
        store = self._current_store()
        with store.connect() as conn:
            return {
                "outcomes": edge_summary(conn, days=days),
                "backtests": list_backtests(conn, limit=20),
            }

    def execute_backtest(self, params: dict) -> dict:
        store = self._current_store()
        timeframe = params.get("timeframe") or "5m"
        symbols = params.get("symbols") or self._universe(store)[:15]
        bars_map: dict[str, list[dict]] = {}
        for sym in symbols:
            bars, _, _ = self._load_bars(store, sym, interval=timeframe, limit=300)
            if len(bars) >= 15:
                bars_map[sym] = bars
        result = run_order_flow_backtest(
            bars_map,
            mode=params.get("mode", "combined"),
            min_confluence=int(params.get("min_confluence", 4)),
            timeframe=timeframe,
            max_block_age_bars=int(params.get("max_block_age_bars", 20)),
            vwap_filter=params.get("vwap_filter", "all"),
            session_window=params.get("session_window", "all"),
            stop_rule=params.get("stop_rule", "atr50"),
            target_r=float(params.get("target_r", 1.5)),
            slippage_bps=float(params.get("slippage_bps", 5.0)),
            product=params.get("product", "intraday"),
        )
        with store.connect() as conn:
            saved = save_backtest(conn, {
                "mode": result["mode"],
                "timeframe": result["timeframe"],
                "params": result["params"],
                "summary": {
                    "overall": result["overall"],
                    "in_sample": result["in_sample"],
                    "out_of_sample": result["out_of_sample"],
                    "random_control": result["random_control"],
                },
                "sample_count": result["sample_count"],
                "edge_verdict": result["edge_verdict"],
            })
        result["id"] = saved["id"]
        result["created_at"] = saved["created_at"]
        result["symbols_tested"] = len(bars_map)
        return result

    def symbol_ai_evidence(self, symbol: str) -> dict | None:
        """Deterministic order-flow summary for AI specialists (0 LLM tokens)."""
        try:
            store = self._current_store()
            quotes, _ = self._market.quote_snapshot([symbol]) if not self._fixture_mode() else ({}, "SIMULATED")
            item = self._build_symbol_item(store, symbol, quotes, interval="5m")
            if item.get("data_source") == "UNAVAILABLE":
                return None
            ob = item.get("best_ob")
            return {
                "data_source": item["data_source"],
                "as_of": item["as_of"],
                "direction": item["direction"],
                "confluence": item["confluence"],
                "agree": item["agree"],
                "available_checks": item["available_checks"],
                "buy_pct": item["buy_pct"],
                "buy_pct_source": item["buy_pct_source"],
                "cvd": item["cvd"],
                "vwap": item["vwap"],
                "poc": item["poc"],
                "imbalance_pct": item["imbalance_pct"],
                "liquidity_score": item["liquidity_score"],
                "active_ob": {
                    "side": ob["side"], "status": ob["status"], "zone": [ob["zone_low"], ob["zone_high"]],
                    "distance_pct": ob["distance_pct"], "quality_score": ob["quality_score"],
                    "reference_stop": ob["reference_stop"], "vwap_aligned": ob["vwap_aligned"],
                } if ob else None,
            }
        except Exception as exc:  # noqa: BLE001
            log.warning("order_flow summary failed for %s: %s", symbol, exc)
            return None
