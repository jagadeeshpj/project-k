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
