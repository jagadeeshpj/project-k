"""Dated Indian cash-equity fee estimates and separately modeled execution friction."""

from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from backend.lifecycle import round_div

UPSTOX_TARIFF = "https://upstox.com/brokerage-charges/"
NSE_LEVIES = "https://www.nseindia.com/static/invest/first-time-investor-sebi-turnover-fees-stt-other-levies"
BSE_TARIFF = "https://www.bseindia.com/markets/MarketInfo/DownloadAttach.aspx?attachedId=8a7fec3a-95bc-4bd2-82de-76e2a84e2915&id=20250429-51#page=46"
UPSTOX_CALCULATOR = "https://upstox.com/developer/api-documentation/get-brokerage/"
CONTRACT_STT = "https://nsearchives.nseindia.com/content/circulars/cmtr5588.htm"
NSE_2026 = date(2026, 3, 1)
NSE_2024 = date(2024, 10, 1)
LEGACY_FEE_RATE = 0.00035
Product = Literal["intraday", "delivery"]


class BrokeragePlan(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    intraday_bps: Decimal = Field(Decimal(10), ge=0, le=Decimal(10), decimal_places=2)
    intraday_cap_paise: int = Field(2000, ge=0, le=3000)
    delivery_cap_paise: int = Field(2000, ge=0, le=3000)
    delivery_dp_paise: int = Field(2000, ge=0, le=10_000)


BASIC = BrokeragePlan()

SCHEMA = """
CREATE TABLE IF NOT EXISTS paper_position_terms (
    symbol TEXT PRIMARY KEY REFERENCES positions(symbol) ON DELETE CASCADE,
    terms TEXT NOT NULL, origin TEXT NOT NULL CHECK(origin IN ('MANUAL','AGENT')),
    strategy TEXT, session_id TEXT REFERENCES trading_sessions(id), created INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS paper_fill_costs (
    order_id INTEGER PRIMARY KEY REFERENCES orders(id), isin TEXT NOT NULL,
    trading_day TEXT NOT NULL, product TEXT NOT NULL, terms TEXT NOT NULL, charges TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS paper_fill_costs_issuer_day ON paper_fill_costs(isin,trading_day);
"""


class EquityInstrument(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    exchange: Literal["NSE", "BSE"]
    isin: str = Field(pattern=r"^IN[A-Z0-9]{10}$")
    bse_fee_per_crore: int | None = Field(default=None, ge=0, le=10000)


class PaperTerms(EquityInstrument):
    product: Product
    plan: BrokeragePlan


def brokerage_for(conn):
    row = conn.execute("SELECT value FROM settings WHERE key='paper_brokerage'").fetchone()
    return BrokeragePlan.model_validate_json(row[0]) if row else BASIC


def stored_terms(conn, symbol):
    row = conn.execute("SELECT terms FROM paper_position_terms WHERE symbol=?", (symbol,)).fetchone()
    return PaperTerms.model_validate_json(row[0]) if row else None


def paper_charges(conn, terms, day, side, turnover):
    if not terms:
        return legacy_charges(turnover)
    dp_due = terms.product == "delivery" and side == "SELL" and not conn.execute("""SELECT 1 FROM paper_fill_costs
            WHERE isin=? AND trading_day=? AND CAST(charges->>'dp' AS INTEGER)>0 LIMIT 1""", (terms.isin, day)).fetchone()
    return equity_charges(turnover, day=date.fromisoformat(day), product=terms.product, side=side,
                          exchange=terms.exchange, plan=terms.plan, bse_fee_per_crore=terms.bse_fee_per_crore, dp_due=dp_due)


def record_paper_cost(conn, order_id, terms, day, fees):
    conn.execute("INSERT INTO paper_fill_costs VALUES(?,?,?,?,?,?)",
                 (order_id, terms.isin, day, terms.product, terms.model_dump_json(), json.dumps(asdict(fees))))


@dataclass(frozen=True)
class Charges:
    brokerage: int = 0
    stt: int = 0
    exchange: int = 0
    sebi: int = 0
    stamp: int = 0
    gst: int = 0
    dp: int = 0
    ipft: int = 0
    legacy: int = 0

    @property
    def total(self):
        return sum(asdict(self).values())

    def difference(self, previous):
        return Charges(**{key: value - getattr(previous, key) for key, value in asdict(self).items()})


def nearest_paise(value):
    return int(value.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def legacy_charges(turnover_paise):
    return Charges(legacy=round_div(turnover_paise * 7, 20000))


def exchange_rates(day, exchange, bse_fee_per_crore=None):
    if day < NSE_2024:
        raise ValueError("Dated exchange tariffs are available from 1 October 2024. Select current-tariff normalization for earlier data.")
    if exchange == "NSE":
        return (307, 0) if day >= NSE_2026 else (297, 10)
    if exchange == "BSE" and bse_fee_per_crore is not None and 0 <= bse_fee_per_crore <= 10000:
        return bse_fee_per_crore, 0
    raise ValueError("BSE charges require a verified per-crore rate for the selected scrip group")


def equity_charges(turnover, *, day, product, side, exchange="NSE", plan=BASIC, bse_fee_per_crore=None,
                   already_filled=0, dp_due=True):
    """Return the incremental order estimate in paise. `dp_due` applies to the first sell per ISIN/day."""
    if type(turnover) is not int or type(already_filled) is not int or turnover <= 0 or already_filled < 0:
        raise ValueError("Supply a positive fill turnover and a nonnegative previous order turnover in paise")
    if product not in {"intraday", "delivery"} or side not in {"BUY", "SELL"}:
        raise ValueError("Select cash-equity intraday or delivery and a valid transaction side")
    transaction_rate, ipft_rate = exchange_rates(day, exchange, bse_fee_per_crore)

    def cumulative(gross, with_dp):
        if not gross:
            return Charges()
        if product == "intraday":
            brokerage = min(plan.intraday_cap_paise, gross * plan.intraday_bps / Decimal(10_000))
            stt_rate = Decimal("0.00025") if side == "SELL" else Decimal(0)
            stamp_rate = Decimal("0.00003")
        else:
            brokerage = min(plan.delivery_cap_paise, gross * Decimal("0.025"))
            stt_rate = Decimal("0.001")
            stamp_rate = Decimal("0.00015")
        exchange_cost = Decimal(gross) * transaction_rate / 10_000_000
        ipft_cost = Decimal(gross) * ipft_rate / 10_000_000
        dp = plan.delivery_dp_paise if product == "delivery" and side == "SELL" and with_dp else 0
        brokerage_paise = nearest_paise(Decimal(brokerage))
        exchange_paise = nearest_paise(exchange_cost)
        ipft_paise = nearest_paise(ipft_cost)
        sebi = nearest_paise(Decimal(gross) / 1_000_000)
        taxable = brokerage_paise + exchange_paise + ipft_paise + sebi + dp
        return Charges(brokerage_paise, nearest_paise(gross * stt_rate), exchange_paise, sebi,
                       nearest_paise(gross * stamp_rate) if side == "BUY" else 0,
                       round_div(taxable * 18, 100), dp, ipft_paise)

    return cumulative(turnover + already_filled, dp_due).difference(cumulative(already_filled, False))


def contract_stt_increment(previous_stt_paise, additional_stt_paise):
    """Apply client-day STT rupee rounding incrementally rather than rounding each fill."""
    if previous_stt_paise < 0 or additional_stt_paise < 0:
        raise ValueError("STT accrual cannot be negative")
    return 100 * (round_div(previous_stt_paise + additional_stt_paise, 100) - round_div(previous_stt_paise, 100))


def adverse_price(mark, side, *, spread_bps=0, slippage_bps=0, impact_bps=0):
    """Model one half-spread plus additional slippage and impact exactly once in the fill price."""
    if mark <= 0 or side not in {"BUY", "SELL"} or any(not 0 <= part <= 200 for part in (spread_bps, slippage_bps, impact_bps)):
        raise ValueError("Invalid mark, side or execution friction assumption")
    spread_and_slip = spread_bps + 2 * (slippage_bps + impact_bps)
    direction = 1 if side == "BUY" else -1
    return round_div(mark * (20_000 + direction * spread_and_slip), 20_000)


def affordable_shares(cash, price, fees, *, maximum=None):
    """Largest whole-share order whose cost fits the cash limit under the supplied fee function."""
    if cash < price or price <= 0:
        return 0
    low = 0
    high = cash // price if maximum is None else min(cash // price, maximum)
    while low < high:
        middle = (low + high + 1) // 2
        gross = middle * price
        if gross + fees(gross).total <= cash:
            low = middle
        else:
            high = middle - 1
    return low


def target_envelope(cash, mark, target, spread_bps, fees):
    """Evaluate the configured target scenario. No probability or expected return is implied."""
    assumptions = {"spread_bps": spread_bps, "slippage_bps": 5, "impact_bps": 5}
    entry = adverse_price(mark, "BUY", **assumptions)
    exit_price = adverse_price(target, "SELL", **assumptions)
    quantity = affordable_shares(cash, entry, lambda gross: fees("BUY", gross), maximum=10_000)
    if not quantity:
        return {**assumptions, "quantity": 0, "conclusion": "WAIT", "reason": "One share and entry charges exceed available capital"}
    charges = fees("BUY", quantity * entry).total + fees("SELL", quantity * exit_price).total
    friction = quantity * ((entry - mark) + (target - exit_price))
    gross = quantity * (target - mark)
    # Include another 10 bps of entry value as a deterministic admission buffer.
    safety = round_div(quantity * entry, 1000)
    net = gross - friction - charges - safety
    return {**assumptions, "quantity": quantity, "target_paise": target, "entry_estimate_paise": entry,
            "gross_target_movement_paise": gross, "modeled_friction_paise": friction, "charges_paise": charges,
            "safety_buffer_paise": safety, "net_target_scenario_paise": net, "conclusion": "REVIEW" if net > 0 else "WAIT",
            "reason": None if net > 0 else "Configured target fails to cover modeled costs and buffer"}


def horizon_cost_feasibility(horizon: str, price_paise: int, budget_paise: int, spread_bps: int, *,
                             stop_pct: float, target_pct: float, min_reward_risk: float = 1.5,
                             plan: BrokeragePlan | None = None, slippage_bps: int = 5, impact_bps: int = 5,
                             exchange: str = "NSE", day: str = "2026-12-27") -> dict:
    """Deterministically screen whether a horizon's stop/target plan clears net R:R after costs."""
    if price_paise <= 0:
        raise ValueError("price_paise must be positive")
    if budget_paise < 0:
        raise ValueError("budget_paise cannot be negative")
    if stop_pct <= 0 or stop_pct >= 100 or target_pct <= 0:
        raise ValueError("stop_pct must be in (0, 100) and target_pct must be positive")
    trade_day = date.fromisoformat(day) if isinstance(day, str) else day
    product: Product = "intraday" if horizon == "intraday" else "delivery"
    active_plan = BASIC if plan is None else plan
    floor = max(Decimal("1.5"), Decimal(str(min_reward_risk)))
    friction = {"spread_bps": spread_bps, "slippage_bps": slippage_bps, "impact_bps": impact_bps}
    entry_fill = adverse_price(price_paise, "BUY", **friction)
    raw_stop = nearest_paise(Decimal(price_paise) * (Decimal(1) - Decimal(str(stop_pct)) / Decimal(100)))
    raw_target = nearest_paise(Decimal(price_paise) * (Decimal(1) + Decimal(str(target_pct)) / Decimal(100)))
    if raw_stop <= 0:
        raise ValueError("Computed stop price must be positive")
    stop_fill = adverse_price(raw_stop, "SELL", **friction)
    target_fill = adverse_price(raw_target, "SELL", **friction)

    def fees(side: str, gross: int) -> Charges:
        return equity_charges(gross, day=trade_day, product=product, side=side, exchange=exchange, plan=active_plan)

    qty = affordable_shares(budget_paise, entry_fill, lambda gross: fees("BUY", gross))
    base = {
        "horizon": horizon,
        "product": product,
        "exchange": exchange,
        "day": trade_day.isoformat(),
        "price_paise": price_paise,
        "budget_paise": budget_paise,
        "spread_bps": spread_bps,
        "slippage_bps": slippage_bps,
        "impact_bps": impact_bps,
        "stop_pct": stop_pct,
        "target_pct": target_pct,
        "min_reward_risk": float(floor),
        "qty": qty,
        "entry_fill_paise": entry_fill,
        "stop_paise": raw_stop,
        "target_paise": raw_target,
        "stop_fill_paise": stop_fill,
        "target_fill_paise": target_fill,
    }
    if qty < 1:
        return {
            **base,
            "gross_paise": 0,
            "buy_fee_paise": 0,
            "sell_fee_paise": 0,
            "stop_sell_fee_paise": 0,
            "slip_impact_spread_paise": 0,
            "round_trip_cost_paise": 0,
            "round_trip_cost_pct": 0.0,
            "net_risk_paise": 0,
            "net_reward_paise": 0,
            "net_reward_risk": 0.0,
            "feasible": False,
            "reason": "COST_INFEASIBLE",
        }

    gross_paise = qty * price_paise
    buy_fee_paise = fees("BUY", qty * entry_fill).total
    sell_fee_paise = fees("SELL", qty * target_fill).total
    stop_sell_fee_paise = fees("SELL", qty * stop_fill).total
    slip_impact_spread_paise = qty * ((entry_fill - price_paise) + (raw_target - target_fill))
    round_trip_cost_paise = buy_fee_paise + sell_fee_paise + slip_impact_spread_paise
    round_trip_cost_pct = round(round_trip_cost_paise / gross_paise * 100, 4)

    gross_risk_paise = (entry_fill - stop_fill) * qty
    gross_reward_paise = (target_fill - entry_fill) * qty
    net_risk_paise = gross_risk_paise + buy_fee_paise + stop_sell_fee_paise
    net_reward_paise = gross_reward_paise - buy_fee_paise - sell_fee_paise
    ratio = Decimal(net_reward_paise) / Decimal(net_risk_paise) if net_risk_paise > 0 else Decimal(0)
    feasible = bool(net_risk_paise > 0 and ratio >= floor)

    return {
        **base,
        "gross_paise": gross_paise,
        "buy_fee_paise": buy_fee_paise,
        "sell_fee_paise": sell_fee_paise,
        "stop_sell_fee_paise": stop_sell_fee_paise,
        "slip_impact_spread_paise": slip_impact_spread_paise,
        "round_trip_cost_paise": round_trip_cost_paise,
        "round_trip_cost_pct": round_trip_cost_pct,
        "net_risk_paise": net_risk_paise,
        "net_reward_paise": net_reward_paise,
        "net_reward_risk": float(ratio),
        "feasible": feasible,
        "reason": None if feasible else "COST_INFEASIBLE",
    }


def compute_r_multiple(net_pnl_paise: int, net_risk_paise: int) -> float | None:
    """Standardized net R-multiple rounded to 2 decimals, or None when net risk is non-positive."""
    if net_risk_paise is None or net_risk_paise <= 0:
        return None
    return round(net_pnl_paise / net_risk_paise, 2)
