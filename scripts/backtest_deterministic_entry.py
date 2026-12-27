"""Read-only deterministic entry backtest on cached 5m candles (SIMULATION ONLY).

Replays a look-ahead-safe bar-computable proxy of the NEXUS PRO momentum entry rule
using cached 5m bars from ``candle_cache_bars``. Opens the SQLite database strictly
read-only (``mode=ro``), never writes to disk, and makes no network/API calls.

All results are labeled ``SIMULATION`` with ``excluded_from_paper_performance: true``.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal
import json
from pathlib import Path
import random
import sqlite3
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.cash_equity_costs import adverse_price, affordable_shares, equity_charges
from backend.lifecycle import paise, round_div
from backend.market_intelligence import rank_quote

DEFAULT_DB_PATH = ROOT / "data" / "nexus.db"
INTERVAL = "5m"
MIN_COMPLETED_BARS = 8
MIN_TURNOVER_RUPEES = 500_000.0
STOP_LOSS_PCT = 2.0
TARGET_PCT = 4.0
IS_FRACTION = 0.6
RANDOM_SEED = 42

MISSING_FOR_LIVE_PARITY = [
    "Bid/ask order-book depth (spread assumed 0 bps beyond modeled slippage_bps)",
    "Real-time exchange circuit limits (lower_circuit_limit / upper_circuit_limit)",
    "Live 45-second streaming tick vs REST quote reconciliation",
    "Cross-sectional market breadth regime (requires >= 30 simultaneously quoted symbols)",
    "Live news/corporate announcements and public intelligence conflict gate",
    "Verified investor gate (financials, disclosures, eligibility)",
    "Multi-agent LLM specialists and Main Brain synthesis",
    "Deterministic Risk Guardian portfolio-level caps and daily loss limits",
]


def to_readonly_uri(db_arg: str) -> str:
    """Convert a filesystem path or file: URI into a strictly read-only SQLite URI."""
    raw = str(db_arg).strip()
    if not raw:
        raise ValueError("Database path must not be empty")
    if raw.startswith("file:"):
        if "mode=" in raw:
            if "mode=ro" not in raw:
                raise ValueError("Database URI must be strictly read-only (mode=ro)")
            return raw
        sep = "&" if "?" in raw else "?"
        return f"{raw}{sep}mode=ro"
    return f"{Path(raw).resolve().as_uri()}?mode=ro"


def open_readonly(db_arg: str) -> tuple[sqlite3.Connection, str]:
    uri = to_readonly_uri(db_arg)
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn, uri


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
        (table_name,),
    ).fetchone()
    return row is not None


def load_5m_bars(conn: sqlite3.Connection) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Load all cached 5m candles grouped by instrument_key -> trade_date -> sorted bars."""
    if not _table_exists(conn, "candle_cache_bars"):
        return {}, _build_inventory({}, [])

    symbol_map: dict[str, str] = {}
    if _table_exists(conn, "discovery_catalog"):
        for row in conn.execute("SELECT instrument_key, symbol FROM discovery_catalog"):
            if row["instrument_key"] and row["symbol"]:
                symbol_map[row["instrument_key"]] = row["symbol"]

    rows = conn.execute(
        """SELECT instrument_key, trade_date, time, open, high, low, close, volume
           FROM candle_cache_bars
           WHERE interval = ?
           ORDER BY instrument_key, trade_date, time""",
        (INTERVAL,),
    ).fetchall()

    grouped: dict[str, dict[str, Any]] = {}
    skipped: list[dict[str, str]] = []
    skipped_keys: set[str] = set()

    for row in rows:
        ikey = row["instrument_key"]
        if not ikey.startswith("NSE_EQ|"):
            if ikey not in skipped_keys:
                skipped_keys.add(ikey)
                skipped.append(
                    {
                        "instrument_key": ikey,
                        "reason": "Non-NSE cash-equity tariff requires verified exchange fee per crore",
                    }
                )
            continue
        entry = grouped.setdefault(
            ikey,
            {
                "instrument_key": ikey,
                "symbol": symbol_map.get(ikey, ikey),
                "days": defaultdict(list),
            },
        )
        entry["days"][row["trade_date"]].append(
            {
                "time": int(row["time"]),
                "trade_date": row["trade_date"],
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
                "volume": int(row["volume"]),
            }
        )

    for entry in grouped.values():
        entry["days"] = dict(sorted(entry["days"].items()))

    return grouped, _build_inventory(grouped, skipped)


def _build_inventory(
    grouped: dict[str, dict[str, Any]],
    skipped: list[dict[str, str]],
) -> dict[str, Any]:
    per_symbol: list[dict[str, Any]] = []
    all_dates: set[str] = set()
    total_bars = 0
    total_symbol_days = 0

    for entry in sorted(grouped.values(), key=lambda item: item["symbol"]):
        days = entry["days"]
        dates = sorted(days.keys())
        bar_count = sum(len(bars) for bars in days.values())
        all_dates.update(dates)
        total_bars += bar_count
        total_symbol_days += len(days)
        per_symbol.append(
            {
                "symbol": entry["symbol"],
                "instrument_key": entry["instrument_key"],
                "bar_count": bar_count,
                "trading_days": len(days),
                "date_range": {"start": dates[0], "end": dates[-1]} if dates else None,
            }
        )

    date_range = (
        {"start": min(all_dates), "end": max(all_dates)} if all_dates else None
    )
    return {
        "interval": INTERVAL,
        "symbol_count": len(per_symbol),
        "symbols": [item["symbol"] for item in per_symbol],
        "bar_count": total_bars,
        "trading_days": total_symbol_days,
        "unique_trading_days": len(all_dates),
        "date_range": date_range,
        "per_symbol": per_symbol,
        "skipped_instruments": skipped,
        "missing_for_live_parity": list(MISSING_FOR_LIVE_PARITY),
    }


def _bar_paise(value: float) -> int:
    return paise(Decimal(str(round(value, 2))))


def _rupees(amount_paise: int) -> float:
    return round(amount_paise / 100, 2)


def simulate_trade(
    *,
    instrument_key: str,
    symbol: str,
    trade_date_str: str,
    bars: list[dict[str, Any]],
    signal_idx: int,
    notional_paise: int,
    slippage_bps: int,
    score: float,
    change_pct: float,
    cum_turnover: float,
    reference_source: str,
) -> dict[str, Any] | None:
    """Simulate a single next-bar-open long entry with 2% stop / 4% target / EOD flat."""
    entry_idx = signal_idx + 1
    if entry_idx >= len(bars):
        return None

    signal_bar = bars[signal_idx]
    entry_bar = bars[entry_idx]
    if entry_bar["open"] <= 0:
        return None

    trade_day = date.fromisoformat(trade_date_str)
    entry_mark_paise = _bar_paise(entry_bar["open"])
    entry_fill_paise = adverse_price(entry_mark_paise, "BUY", slippage_bps=slippage_bps)

    quantity = affordable_shares(
        notional_paise,
        entry_fill_paise,
        lambda gross: equity_charges(
            gross,
            day=trade_day,
            product="intraday",
            side="BUY",
            exchange="NSE",
        ),
    )
    if quantity <= 0:
        return None

    stop_paise = round_div(entry_fill_paise * int(round(100 - STOP_LOSS_PCT)), 100)
    target_paise = round_div(entry_fill_paise * int(round(100 + TARGET_PCT)), 100)

    exit_idx = len(bars) - 1
    exit_mark_paise = _bar_paise(bars[-1]["close"])
    exit_reason = "EOD_FLAT"

    # Conservative tie-break: evaluate gap/stop before target on each bar starting at entry_bar.
    for j in range(entry_idx, len(bars)):
        bar = bars[j]
        open_p = _bar_paise(bar["open"])
        high_p = _bar_paise(bar["high"])
        low_p = _bar_paise(bar["low"])
        if open_p <= stop_paise:
            exit_idx, exit_mark_paise, exit_reason = j, open_p, "STOP"
            break
        if open_p >= target_paise:
            exit_idx, exit_mark_paise, exit_reason = j, open_p, "TARGET"
            break
        if low_p <= stop_paise:
            exit_idx, exit_mark_paise, exit_reason = j, stop_paise, "STOP"
            break
        if high_p >= target_paise:
            exit_idx, exit_mark_paise, exit_reason = j, target_paise, "TARGET"
            break

    exit_bar = bars[exit_idx]
    exit_fill_paise = adverse_price(exit_mark_paise, "SELL", slippage_bps=slippage_bps)

    buy_charges = equity_charges(
        quantity * entry_fill_paise,
        day=trade_day,
        product="intraday",
        side="BUY",
        exchange="NSE",
    )
    sell_charges = equity_charges(
        quantity * exit_fill_paise,
        day=trade_day,
        product="intraday",
        side="SELL",
        exchange="NSE",
    )
    charges_paise = buy_charges.total + sell_charges.total
    gross_pnl_paise = quantity * (exit_mark_paise - entry_mark_paise)
    slippage_cost_paise = quantity * (
        (entry_fill_paise - entry_mark_paise) + (exit_mark_paise - exit_fill_paise)
    )
    net_pnl_paise = quantity * (exit_fill_paise - entry_fill_paise) - charges_paise

    return {
        "instrument_key": instrument_key,
        "symbol": symbol,
        "trade_date": trade_date_str,
        "signal_bar_index": signal_idx,
        "signal_bar_time": signal_bar["time"],
        "entry_bar_index": entry_idx,
        "entry_bar_time": entry_bar["time"],
        "entry_mark_paise": entry_mark_paise,
        "entry_fill_paise": entry_fill_paise,
        "exit_bar_index": exit_idx,
        "exit_bar_time": exit_bar["time"],
        "exit_mark_paise": exit_mark_paise,
        "exit_fill_paise": exit_fill_paise,
        "exit_reason": exit_reason,
        "stop_paise": stop_paise,
        "target_paise": target_paise,
        "quantity": quantity,
        "buy_charges_paise": buy_charges.total,
        "sell_charges_paise": sell_charges.total,
        "charges_paise": charges_paise,
        "slippage_cost_paise": slippage_cost_paise,
        "gross_pnl_paise": gross_pnl_paise,
        "net_pnl_paise": net_pnl_paise,
        "score": score,
        "change_pct": round(change_pct, 4),
        "cum_turnover": round(cum_turnover, 2),
        "reference_source": reference_source,
    }


def summarize_trades(trades: list[dict[str, Any]]) -> dict[str, Any]:
    count = len(trades)
    if count == 0:
        return {
            "trade_count": 0,
            "win_count": 0,
            "loss_count": 0,
            "breakeven_count": 0,
            "win_rate": None,
            "gross_pnl_paise": 0,
            "gross_pnl_rupees": 0.0,
            "slippage_cost_paise": 0,
            "slippage_cost_rupees": 0.0,
            "charges_paise": 0,
            "charges_rupees": 0.0,
            "net_pnl_paise": 0,
            "net_pnl_rupees": 0.0,
            "avg_net_pnl_rupees": None,
            "expectancy_rupees": None,
            "profit_factor": None,
            "max_drawdown_paise": 0,
            "max_drawdown_rupees": 0.0,
            "exit_reasons": {},
        }

    wins = [t["net_pnl_paise"] for t in trades if t["net_pnl_paise"] > 0]
    losses = [t["net_pnl_paise"] for t in trades if t["net_pnl_paise"] < 0]
    breakeven = count - len(wins) - len(losses)
    gross_pnl = sum(t["gross_pnl_paise"] for t in trades)
    slippage_cost = sum(t["slippage_cost_paise"] for t in trades)
    charges = sum(t["charges_paise"] for t in trades)
    net_pnl = sum(t["net_pnl_paise"] for t in trades)

    equity = 0
    peak = 0
    max_dd = 0
    for trade in trades:
        equity += trade["net_pnl_paise"]
        if equity > peak:
            peak = equity
        dd = peak - equity
        if dd > max_dd:
            max_dd = dd

    profit_factor = round(sum(wins) / abs(sum(losses)), 3) if losses else None
    avg_net = round(net_pnl / count / 100, 2)
    return {
        "trade_count": count,
        "win_count": len(wins),
        "loss_count": len(losses),
        "breakeven_count": breakeven,
        "win_rate": round(len(wins) / count, 4),
        "gross_pnl_paise": gross_pnl,
        "gross_pnl_rupees": _rupees(gross_pnl),
        "slippage_cost_paise": slippage_cost,
        "slippage_cost_rupees": _rupees(slippage_cost),
        "charges_paise": charges,
        "charges_rupees": _rupees(charges),
        "net_pnl_paise": net_pnl,
        "net_pnl_rupees": _rupees(net_pnl),
        "avg_net_pnl_rupees": avg_net,
        "expectancy_rupees": avg_net,
        "profit_factor": profit_factor,
        "max_drawdown_paise": max_dd,
        "max_drawdown_rupees": _rupees(max_dd),
        "exit_reasons": dict(sorted(Counter(t["exit_reason"] for t in trades).items())),
    }


def run_backtest(
    db_arg: str,
    *,
    notional_rupees: float = 2500.0,
    score_floor: float = 80.0,
    slippage_bps: int = 5,
    seed: int = RANDOM_SEED,
) -> dict[str, Any]:
    if notional_rupees <= 0:
        raise ValueError("notional must be positive")
    if not 0 <= score_floor <= 100:
        raise ValueError("score_floor must be between 0 and 100")
    if not 0 <= slippage_bps <= 200:
        raise ValueError("slippage_bps must be between 0 and 200")

    notional_paise = paise(Decimal(str(round(notional_rupees, 2))))

    conn, uri = open_readonly(db_arg)
    try:
        grouped, inventory = load_5m_bars(conn)
    finally:
        conn.close()

    strategy_trades: list[dict[str, Any]] = []
    eligible_days: list[dict[str, Any]] = []

    for ikey in sorted(grouped.keys()):
        entry = grouped[ikey]
        symbol = entry["symbol"]
        prev_close: float | None = None

        for trade_date_str, bars in entry["days"].items():
            if not bars:
                continue
            ref_price = prev_close if prev_close and prev_close > 0 else bars[0]["open"]
            ref_source = "prev_session_close" if prev_close and prev_close > 0 else "day_first_open"
            cum_volume = 0
            day_eligible_indices: list[int] = []
            day_trade: dict[str, Any] | None = None

            for i, bar in enumerate(bars):
                cum_volume += max(0, bar["volume"])
                completed_bars = i + 1
                if completed_bars < MIN_COMPLETED_BARS or i + 1 >= len(bars):
                    continue
                if bar["close"] <= 0 or ref_price <= 0:
                    continue
                cum_turnover = bar["close"] * cum_volume
                if cum_turnover < MIN_TURNOVER_RUPEES:
                    continue

                change_pct = (bar["close"] / ref_price - 1.0) * 100.0
                score = rank_quote(
                    {
                        "change_pct": change_pct,
                        "turnover": cum_turnover,
                        "spread": 0.0,
                    },
                    None,
                )
                day_eligible_indices.append(i)

                if day_trade is None and score >= score_floor:
                    candidate = simulate_trade(
                        instrument_key=ikey,
                        symbol=symbol,
                        trade_date_str=trade_date_str,
                        bars=bars,
                        signal_idx=i,
                        notional_paise=notional_paise,
                        slippage_bps=slippage_bps,
                        score=score,
                        change_pct=change_pct,
                        cum_turnover=cum_turnover,
                        reference_source=ref_source,
                    )
                    if candidate is not None:
                        day_trade = candidate

            if day_eligible_indices:
                eligible_days.append(
                    {
                        "instrument_key": ikey,
                        "symbol": symbol,
                        "trade_date": trade_date_str,
                        "bars": bars,
                        "ref_price": ref_price,
                        "ref_source": ref_source,
                        "eligible_indices": day_eligible_indices,
                    }
                )
            if day_trade is not None:
                strategy_trades.append(day_trade)

            prev_close = bars[-1]["close"]

    strategy_trades.sort(key=lambda t: (t["entry_bar_time"], t["exit_bar_time"], t["instrument_key"]))

    split_idx = int(len(strategy_trades) * IS_FRACTION)
    for idx, trade in enumerate(strategy_trades):
        trade["split"] = "IN_SAMPLE" if idx < split_idx else "OUT_OF_SAMPLE"
    in_sample_trades = strategy_trades[:split_idx]
    out_of_sample_trades = strategy_trades[split_idx:]
    split_entry_date = (
        out_of_sample_trades[0]["trade_date"] if out_of_sample_trades else None
    )

    # Matched random-entry control (seed=42) over eligible symbol-days and bar indices.
    rng = random.Random(seed)
    control_trades: list[dict[str, Any]] = []
    target_n = min(len(strategy_trades), len(eligible_days))
    if target_n > 0:
        sampled_days = rng.sample(eligible_days, target_n)
        for day_info in sampled_days:
            bar_idx = rng.choice(day_info["eligible_indices"])
            bars = day_info["bars"]
            cum_volume = sum(max(0, b["volume"]) for b in bars[: bar_idx + 1])
            close_price = bars[bar_idx]["close"]
            cum_turnover = close_price * cum_volume
            change_pct = (close_price / day_info["ref_price"] - 1.0) * 100.0
            score = rank_quote(
                {"change_pct": change_pct, "turnover": cum_turnover, "spread": 0.0},
                None,
            )
            trade = simulate_trade(
                instrument_key=day_info["instrument_key"],
                symbol=day_info["symbol"],
                trade_date_str=day_info["trade_date"],
                bars=bars,
                signal_idx=bar_idx,
                notional_paise=notional_paise,
                slippage_bps=slippage_bps,
                score=score,
                change_pct=change_pct,
                cum_turnover=cum_turnover,
                reference_source=day_info["ref_source"],
            )
            if trade is not None:
                control_trades.append(trade)
        control_trades.sort(key=lambda t: (t["entry_bar_time"], t["exit_bar_time"], t["instrument_key"]))

    all_summary = summarize_trades(strategy_trades)
    is_summary = summarize_trades(in_sample_trades)
    oos_summary = summarize_trades(out_of_sample_trades)
    control_summary = summarize_trades(control_trades)

    net_diff = _rupees(all_summary["net_pnl_paise"] - control_summary["net_pnl_paise"])
    avg_diff = (
        round(all_summary["avg_net_pnl_rupees"] - control_summary["avg_net_pnl_rupees"], 2)
        if all_summary["avg_net_pnl_rupees"] is not None
        and control_summary["avg_net_pnl_rupees"] is not None
        else None
    )

    return {
        "label": "SIMULATION",
        "excluded_from_paper_performance": True,
        "status": "EMPTY_CACHE" if inventory["bar_count"] == 0 else "COMPLETED",
        "warning": (
            "SIMULATION ONLY — excluded from paper/live performance. "
            "Deterministic bar-computable proxy omits live order-book depth, circuit limits, "
            "breadth regime, news/investor gates, LLM specialists, and Risk Guardian caps."
        ),
        "database": {"uri": uri, "read_only": True},
        "parameters": {
            "notional_rupees": notional_rupees,
            "notional_paise": notional_paise,
            "score_floor": score_floor,
            "slippage_bps": slippage_bps,
            "stop_loss_pct": STOP_LOSS_PCT,
            "target_pct": TARGET_PCT,
            "min_completed_bars": MIN_COMPLETED_BARS,
            "min_turnover_rupees": MIN_TURNOVER_RUPEES,
            "product": "intraday",
            "fill_model": "next_bar_open",
            "intrabar_tie_break": "stop_before_target",
            "max_entries_per_symbol_day": 1,
            "is_fraction": IS_FRACTION,
            "random_seed": seed,
            "cost_model": "backend.cash_equity_costs.equity_charges + adverse_price",
        },
        "inventory": inventory,
        "summary": all_summary,
        "splits": {
            "in_sample": is_summary,
            "out_of_sample": oos_summary,
            "split_index": split_idx,
            "split_entry_date": split_entry_date,
        },
        "random_control": {
            "seed": seed,
            "eligible_symbol_days": len(eligible_days),
            "matched_trade_count": control_summary["trade_count"],
            "summary": control_summary,
            "net_pnl_diff_rupees": net_diff,
            "avg_net_pnl_diff_rupees": avg_diff,
        },
        "trades": strategy_trades,
    }


def format_report(result: dict[str, Any]) -> str:
    inv = result["inventory"]
    summ = result["summary"]
    is_s = result["splits"]["in_sample"]
    oos_s = result["splits"]["out_of_sample"]
    ctrl = result["random_control"]
    lines = [
        f"[{result['label']}] excluded_from_paper_performance={result['excluded_from_paper_performance']}",
        f"Status: {result['status']}",
        f"DB (read-only): {result['database']['uri']}",
        f"Inventory: {inv['symbol_count']} symbols, {inv['bar_count']} 5m bars, "
        f"{inv['trading_days']} symbol-days, range={inv['date_range']}",
    ]
    if inv["symbols"]:
        lines.append(f"Symbols: {', '.join(inv['symbols'])}")
    lines.extend(
        [
            f"All trades: n={summ['trade_count']}, win_rate={summ['win_rate']}, "
            f"gross=Rs {summ['gross_pnl_rupees']:.2f}, slippage=Rs {summ['slippage_cost_rupees']:.2f}, "
            f"charges=Rs {summ['charges_rupees']:.2f}, net=Rs {summ['net_pnl_rupees']:.2f}, "
            f"max_dd=Rs {summ['max_drawdown_rupees']:.2f}",
            f"IS (60%): n={is_s['trade_count']}, win_rate={is_s['win_rate']}, net=Rs {is_s['net_pnl_rupees']:.2f}",
            f"OOS (40%): n={oos_s['trade_count']}, win_rate={oos_s['win_rate']}, net=Rs {oos_s['net_pnl_rupees']:.2f}",
            f"Random control (seed={ctrl['seed']}): n={ctrl['matched_trade_count']}, "
            f"net=Rs {ctrl['summary']['net_pnl_rupees']:.2f}, diff=Rs {ctrl['net_pnl_diff_rupees']:.2f}",
            "Missing for full live-rule parity:",
            *[f"  - {item}" for item in inv["missing_for_live_parity"]],
        ]
    )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only deterministic entry backtest on cached 5m candles (SIMULATION ONLY)."
    )
    parser.add_argument(
        "--db",
        default=to_readonly_uri(str(DEFAULT_DB_PATH)),
        help="SQLite database path or read-only file: URI (default: read-only data/nexus.db).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output full JSON report to stdout.",
    )
    parser.add_argument(
        "--notional",
        type=float,
        default=2500.0,
        help="Per-trade notional capital in rupees (default: 2500).",
    )
    parser.add_argument(
        "--score-floor",
        type=float,
        default=80.0,
        help="Minimum rank_quote proxy score to trigger entry (default: 80).",
    )
    parser.add_argument(
        "--slippage-bps",
        type=int,
        default=5,
        help="One-way slippage assumption in bps applied via adverse_price (default: 5).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    result = run_backtest(
        args.db,
        notional_rupees=args.notional,
        score_floor=args.score_floor,
        slippage_bps=args.slippage_bps,
    )
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(format_report(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
