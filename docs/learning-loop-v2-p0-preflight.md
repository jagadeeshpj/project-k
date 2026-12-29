# Learning Loop V2 — P0 Preflight Report

> Read-only snapshot taken against `file:data/nexus.db?mode=ro`. Zero database rows, schema versions, settings, or runtime services were modified.

## 1. Repository & Branch State

| Item | Value |
| --- | --- |
| Integration branch | `release/rc1` (local-only; no push/merge/restart) |
| Local `HEAD` | `aa3b405` |
| `origin/release/rc1` | `aa3b405` (matches local `HEAD`) |
| `main` | `753b12a` |
| `SCHEMA_VERSION` (`PRAGMA user_version`) | `18` |
| Pre-existing dirty working tree entries | `33` (untouched and excluded from P0 scope) |
| Live server (port `8001`) | Not touched |

## 2. Codebase Reuse Map

| Module | What Is Reused | Gap / Addition Needed for Learning Loop V2 |
| --- | --- | --- |
| `backend/strategy_book.py` | Per-horizon `Strategy` & `StrategyBook` models (`intraday`, `swing`, `short_term`, `long_term`, `multibagger`), `load`/`save`, `guard`, `capital_room`, `time_exits_due`, `paper_position_strategy` table, and `strategy_book_applied` audit hook. | Horizon-neutral V1.0 strategy seeding into learning registry without changing `authorized` flags or live parameters. |
| `backend/walkforward.py` | Chronological walk-forward split (50% dev / 30% 3-fold validation / 20% holdout), statutory charge + spread + slippage simulation (`adverse_price`, `equity_charges`), `strategy_evaluations` table, and `max_drawdown_pct=12` default. | Generalize beyond SMA window `(10, 20, 40)` breakout studies to score labelled learning signals and enforce `min_total_signals=300`, `min_holdout_signals=100`, and `INSUFFICIENT_DATA` gating. |
| `backend/backtest.py` | Next-open chronological replay, `Candle` validation, `detect_unadjusted_actions`, `BacktestRequest`, fee-basis modes (`current`, `dated`, `legacy`), and statutory cost accounting. | Integrate with slippage-stress sweeps (`slippage_stress_pass_pct=50`) and separate real/paper outcomes from `SIMULATED` data sources. |
| `backend/order_flow_backtest.py` | Look-ahead-free signal evaluation (`[0..i]`, fills strictly on `j > confirmed_idx`), conservative stop-before-target rule, 60/40 IS/OOS split, matched-side random-entry control, and `_round_trip_cost_pct` using `cash_equity_costs`. | Connect closed alert outcomes back to `order_flow_alert_outcomes` once intraday bars are backfilled. |
| `backend/outcome_labeler.py` | `candidate_outcomes` and `order_flow_alert_outcomes` schemas, additive column helper (`ensure_schema`), `record_trade_close_outcome` with standardized net R-multiple (`compute_r_multiple`), and `data_source` tagging (`PAPER_CLOSE`, etc.). | Backfill / wire close hooks so future closed paper trades and shadow alerts populate `candidate_outcomes` and `order_flow_alert_outcomes` automatically. |
| `backend/engine.py` | Specialist prompt assembly, untrusted `bundle["historical_note"]` injection (`memories(store, evidence["symbol"], role)` and `historical_findings`), strict JSON validation, and explicit disclaimer that historical notes are untrusted context only. | Gate any new learning advisory notes behind `learning_advisory_notes_enabled=False` and predictions behind `agent_predictions_enabled=False`; keep free-only quota (`learning_ai_daily_calls=20`). |
| `backend/core.py` | Append-only `audit_log` with SHA-256 hash chaining (`audit_hash`), `AUDIT_TRIGGERS` (`BEFORE UPDATE/DELETE`), `verify_audit_chain`, external checkpoints (`AUDIT_CHECKPOINT_EVERY=50`), and `SCHEMA_VERSION=18`. | Keep `SCHEMA_VERSION = 18` unchanged for clean rollback; add new learning tables additively (`CREATE TABLE IF NOT EXISTS`). |
| `backend/static/ws/activity.js` | Explicit decision-status messaging (e.g. `HOLD_TIP`, `"Entry not approved (not an open position)"`). | Reuse non-actionable/advisory badge wording for learning proposals and `INSUFFICIENT_DATA` states. |
| `backend/static/ws/portfolio.js` | Explicit manual authorization checkbox + refusal banner pattern (`"Manual authorization (never auto-executes)"`, backend 5/5 approval requirement). | Reuse manual-approval control pattern for promoting learning lessons/candidates (never auto-apply). |
| `backend/static/ws/home.js` | Qualified/status counters, news approval flags, and complex-route approval warnings (no silent fallback). | Surface learning progress (`X / 300`), `INSUFFICIENT_DATA` badge, and free-only quota status without implying profitability. |
| `backend/static/ws/settings-x.js` | Default-OFF authorization copy (`"Every strategy is off until you authorize it here; research never authorizes trading"`), `PUT /api/strategies` save/reload pattern, and read-only trading-mode lock display. | Add default-OFF toggles for `learning_advisory_notes_enabled` and `agent_predictions_enabled` using the same explicit opt-in UX. |

## 3. Exact Database Counts (`file:data/nexus.db?mode=ro`)

### 3.1 Labelled-Outcome Counts by Source

| Source Bucket | Labelled Count | Notes |
| --- | ---: | --- |
| `PAPER` | `0` | `candidate_outcomes` has `0` rows total (no `PAPER_CLOSE` or other paper source rows). |
| `SHADOW` | `0` | `order_flow_alert_outcomes` has `6` rows total (`MANAKSIA` x3, `RELIANCE`, `DRREDDY`, `WIPRO`), `0` labeled (`ret_close IS NOT NULL OR first_hit IS NOT NULL`). |
| `SYNTHETIC` | `0` | `candidate_outcomes` has `0` rows; no synthetic/mock fills present in `orders`. |
| `LEGACY` | `0` | `candidate_outcomes` has `0` rows; `orders` contains only `2026-12-28` paper fills. |
| **Total Labelled** | **`0`** | **`0` / `300` (`0.0%`)** |

### 3.2 Full Supporting Table Snapshot

| Table / Query | Count / Breakdown |
| --- | --- |
| `candidate_outcomes` | `0` total (breakdown by `data_source`, `horizon`: empty) |
| `order_flow_alert_outcomes` | `6` total, `0` labeled (`ret_close IS NOT NULL OR first_hit IS NOT NULL`) |
| `order_flow_alerts` | `271` total |
| `orders` | `4` fills = **2 closed intraday paper round-trips** on `2026-12-28` (all `status='FILLED'`, no synthetic/mock rows):<br>- `ORIENTHOT` (qty 4): BUY `id=1` @ `₹180.18` (fee `₹0.89`, realized `-89p`) -> SELL `id=3` @ `₹179.04` (fee `₹1.05`, realized `-561p`)<br>- `QPOWER` (qty 1): BUY `id=2` @ `₹1750.75` (fee `₹2.17`, realized `-217p`) -> SELL `id=4` @ `₹1750.00` (fee `₹2.56`, realized `-331p`) |
| `paper_fill_costs` | `4` rows (1 per order `1..4`; NSE intraday tariff recorded for `INE750A01020` and `INE0SII01026`) |
| `shortlist_outcomes` | `696` total (`BLOCKED`: `265`, `INCOMPLETE`: `267`, `MONITOR`: `164`) |
| `decisions` | `391` total (`BUY`: `17`, `HOLD`: `258`, `INCOMPLETE`: `116`) |
| `opportunity_records` | `407` total |
| `agent_memory` | `2,262` total |
| `pit_snapshots` | `3,981` total |
| `audit_log` | `18,587` total |
| `strategy_evaluations` | `0` total |

## 4. What Is Missing Before Validation Can Pass

1. **No labelled paper trade outcomes yet (`candidate_outcomes = 0`)**: The 2 closed paper round-trips on `2026-12-28` (`ORIENTHOT` and `QPOWER`) occurred before `backend/outcome_labeler.py` was wired into trade close handling.
2. **No labelled shadow outcomes yet (`order_flow_alert_outcomes` labeled `= 0 / 6`)**: All 6 tracked rows currently have `ret_close = NULL` and `first_hit = NULL`.
3. **Bar backfill pending Upstox OAuth refresh**: `2026-12-28` intraday/session bar backfill is blocked until Upstox OAuth is refreshed.
4. **Statistical sample size not met**: Even after backfilling the 2 closed paper trades and 6 shadow alerts, the dataset would still be far below the validation floor (`300` total / `100` holdout).

## 5. Minimum Data Requirements & Validation Status

| Requirement | Threshold | Current | Progress |
| --- | ---: | ---: | ---: |
| Total labelled signals | `300` | `0` | **`0 / 300` (`0.0%`)** |
| Holdout labelled signals | `100` | `0` | **`0 / 100` (`0.0%`)** |

**Explicit Validation Statement:** Because `0 / 300` (`0.0%`) labelled signals exist (`0 / 100` in holdout), Learning Loop V2 validation **MUST return `INSUFFICIENT_DATA`**. No profitability, edge, expectancy improvement, or promotion readiness is claimed.

## 6. Safety & Cost Snapshot

| Guardrail / Metric | Current State |
| --- | --- |
| Upstox integration | Strictly **READ-ONLY** |
| `REAL_ORDERS_PERMITTED` (`backend/trading_mode.py:8`) | `False` (build-time constant lock) |
| `live_execution_enabled` (`backend/app.py:524`) | `False` (`{"status": "ok", "mode": "PAPER", "live_execution_enabled": False}`) |
| DB `settings.mode` | `PAPER` |
| Current `strategy_book` (read-only snapshot) | All 5 horizons present (`intraday`: `₹7,500`, `swing`: `₹2,500`, `short_term`: `₹1,000`, `long_term`: `₹1,000`, `multibagger`: `₹1,000`); untouched by P0 |
| Paid Gemini Slot #1 (`ai_provider_keys:gemini`) | Slot 1 `tier="paid"`, `role_scope="main_agent"`, `monthly_cap_inr=950.0` — **untouched** by Learning Loop V2 (which uses free-only quota) |
| `paid_ai_usage_inr` (truthful DB read) | **`87` calls**, **`₹10.813477` INR total**, `36,956` tokens (`provider="gemini_paid"`, `model="gemini-3.5-flash"`, day range `2026-12-28` to `2026-12-28`). Zero modifications made. |
| Learning Loop V2 AI cost scope | **$0** (free-only learning quota; no paid API/data subscriptions) |
