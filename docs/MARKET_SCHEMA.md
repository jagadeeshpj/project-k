# NEXUS PRO — Canonical Market Schema (`market_schema` v1 / SQLite v18)

Package: `backend/market_schema/`  
Schema version constant: `SCHEMA_VERSION = 1`  
Additive SQLite migration: `user_version = 18` (`market_instruments`, `corporate_actions`)

## Design Guarantees
1. **Zero Import Side Effects**: Importing `backend.market_schema` performs no filesystem I/O, no SQLite access, no network calls, no logging setup, and no optional heavy imports (`pyarrow` is imported lazily only inside `tick_arrow_schema()`).
2. **Exact Integer Money**: Every price is an `int` in **paise** (`1 INR = 100 paise`). Ingestion converts floating-point/string inputs via `Decimal` with `ROUND_HALF_UP` (`to_paise()`), eliminating binary float rounding traps.
3. **Exact Integer Timestamps**:
   - `exchange_ts_ns`: UTC epoch nanoseconds (`int | None`)
   - `recv_wall_ns`: UTC epoch nanoseconds (`int`)
   - `recv_mono_ns`: monotonic nanoseconds from `time.monotonic_ns()` (`int`)
4. **Effective-Dated Identity**: `Instrument` uses `(venue, symbol, series, effective_from)` so duplicate NSE/BSE listings or symbol renames never collide.

## Canonical Types (`backend/market_schema/models.py`)
- `DepthLevel(level, bid_paise, bid_qty, ask_paise, ask_qty)`
- `Tick(schema_version, source, venue, symbol, instrument_key, seq, exchange_ts_ns, recv_wall_ns, recv_mono_ns, ltp_paise, prev_close_paise, volume, bid_paise, bid_qty, ask_paise, ask_qty, depth, dq_flags, raw_pre_flag)`
- `Bar(schema_version, source, venue, symbol, instrument_key, interval, bar_start_ns, bar_end_ns, open_paise, high_paise, low_paise, close_paise, volume, trades, vwap_paise, is_closed, dq_flags)`
- `Instrument(venue, symbol, series, instrument_key, effective_from, effective_to, isin, name, tick_size_paise, lot_size, segment, exchange_token, active)`
- `CorporateAction(venue, symbol, series, action_type, ex_date, record_date, ratio_num, ratio_den, cash_paise, source, notes, isin)`

## DQ Flag Bitmask (`R1`–`R9`)
| Bit | Constant | Code | Meaning |
|---|---|---|---|
| `1 << 0` | `DQ_R1_INVALID_PRICE` | `R1` | Non-finite or `<= 0` price |
| `1 << 1` | `DQ_R2_INVALID_VOLUME` | `R2` | Negative volume |
| `1 << 2` | `DQ_R3_OUT_OF_ORDER` | `R3` | Regressed exchange timestamp for instrument |
| `1 << 3` | `DQ_R4_DUPLICATE` | `R4` | Exact duplicate tick tuple |
| `1 << 4` | `DQ_R5_STALE_FEED` | `R5` | Feed lag exceeds staleness threshold |
| `1 << 5` | `DQ_R6_CROSSED_BOOK` | `R6` | Best bid `>` best ask |
| `1 << 6` | `DQ_R7_PRICE_JUMP` | `R7` | Jump exceeds configured threshold vs prior valid tick |
| `1 << 7` | `DQ_R8_BAD_TIMESTAMP` | `R8` | Non-positive or future exchange timestamp |
| `1 << 8` | `DQ_R9_MISSING_INSTRUMENT` | `R9` | Missing venue, symbol, or instrument key |

## Additive SQLite Schema v18 (`backend/market_schema/sql.py`)
- `market_instruments`: `PRIMARY KEY (venue, symbol, series, effective_from)`, indexes on `(instrument_key, effective_from DESC)` and `(isin, venue)`.
- `corporate_actions`: `UNIQUE (venue, symbol, series, action_type, ex_date)`, index on `(venue, symbol, ex_date DESC)`.
- Existing tables, rows, and audit chain are completely untouched.
