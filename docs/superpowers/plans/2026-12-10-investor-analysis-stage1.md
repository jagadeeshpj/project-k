# Investor Analysis Stage 1 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Give the five NEXUS PRO specialists deterministic Indian-market investor analysis (comparable-quarter earnings, ownership trend, tagged filings/news, red flags, data age) and enforce stale-data and governance gates in Python before any approval or paper BUY.

**Architecture:** Pure analysis functions in `backend/investor_analysis.py` feed `Engine.evidence`; `backend/investor_gate.py` evaluates gates after the five reviews, persists every verdict (schema 15) and is re-checked inside `core.commit_paper_fill`, the single BUY commit path. A localhost API and one UI card expose the same analysis.

**Tech Stack:** Python 3 / FastAPI / SQLite (WAL) / pydantic v2 / pytest + httpx2 MockTransport; vanilla ES modules; Playwright (Edge) e2e.

**Spec:** `docs/superpowers/specs/2026-12-10-investor-analysis-stage1-design.md` (§9 and §10 are binding and win over §1–§8).

## Global Constraints

- Live trading stays disabled; `/api/health` keeps `live_execution_enabled: False`.
- Five-agent architecture, `ROLES`, `REQUIRED_EVIDENCE`, `REVIEW_REQUEST_SLOTS` and `unanimous()` unchanged.
- No extra AI requests: gate is post-hoc; malformed/missing `flag_reviews` is never a validator failure.
- Upstox: only two new fetches — quarterly consolidated income statement (cache key `financial:{isin}:income-statement:quarterly`, TTL 1800 s) and share-holdings (key `shareholding:{isin}`, TTL 21600 s), both via `lifecycle.cached`.
- Stale threshold: settings key `investor_gate`, `stale_after_days` default 135, allowed 30–365.
- Data states exactly `FRESH` | `STALE` | `MISSING`; verdicts exactly `PASS` | `HOLD` | `INSUFFICIENT_DATA`. Missing is never zero or healthy.
- `publication_at` stored as null with note "not supplied by source"; never guessed.
- Never gated: any SELL, protective/emergency/liquidation exits, order or rotation cancellation.
- Schema 15 via existing `Store()` backup path (`label=f"pre-schema-{SCHEMA_VERSION}"` already produces `pre-schema-15`).
- Unknown values render "unavailable", never 0. No buy/sell/"cheap"/"expensive" wording in deterministic output or prompts.
- CSS: existing tokens only, no hard-coded hex.
- Routes guarded by `upstox_routes.localhost_settings`.
- Every existing test stays green (update only the two `user_version == 14` assertions).

## Review Focus

1. Same symbol in two venues (`INFY` vs `BSE:INFY`): verdicts keyed by the exact ledger symbol; a failed NSE verdict must block NSE manual BUY, not silently pass because the lookup used another key. → test in Task 6.
2. Upstox share-holdings period labels not adjacent quarters (e.g. "Mar 2026" then "Sep 2025"): must not create a CRITICAL `PROMOTER_STAKE_DOWN`. → test in Task 1.
3. LLM returns `flag_reviews` with a code that is not in the flag list, or duplicates one code twice to cover two flags: extra/duplicate entries never mark another flag addressed. → test in Task 3.
4. Quarterly fetch raises (Upstox 429) while yearly data exists: review proceeds, data_state `MISSING`, verdict `INSUFFICIENT_DATA`, issue recorded, no crash. → test in Task 4.
5. Gate verdict older than `PASS_TTL_SECONDS` when an autonomous BUY commits (slow path): must be rejected, not accepted on an old PASS. → test in Task 6.

---

### Task 0: Environment and baseline

**Files:** none in source (creates `.venv/`, `node_modules/`).

- [ ] **Step 1:** From the project root run `python -m venv .venv` then `.\.venv\Scripts\python.exe -m pip install -r requirements.txt` and `npm ci`. Expected: installs without error (if a pinned package fails on the local Python, stop and report; do not change pins silently).
- [ ] **Step 2:** Run `.\.venv\Scripts\python.exe -m pytest -q` and record the pass/fail count in `TEST_REPORT.md` under a new dated "Baseline before Investor Analysis Stage 1" line. Expected: all pass (record any pre-existing failure verbatim; do not fix unrelated ones).
- [ ] **Step 3 (only if the operator approved git):** `git init`, add a `.gitignore` check for `.venv/ node_modules/ data/`, commit "chore: baseline before investor analysis".

### Task 1: Pure investor analysis functions

**Files:**
- Create: `backend/investor_analysis.py`
- Test: `tests/test_investor_analysis.py`

**Interfaces:**
- Consumes: `investment.financial_series(statements, frequency)` rows (keys `period_ending`, `revenue_cr`, `operating_profit_cr`, `net_profit_cr`, `revenue_yoy_pct`, `earnings_yoy_pct`, `operating_margin_pct`, `net_margin_pct`).
- Produces:
  - `earnings_view(quarterly_rows: list[dict], today: date, stale_after_days: int = 135, retrieved_at: str | None = None) -> dict` with keys `data_state`, `reporting_period_end`, `publication_at` (None), `publication_note`, `source_retrieved_at`, `age_days`, `latest`, `year_ago` (None if absent), `yoy` (`revenue_pct`, `net_profit_pct`, `operating_margin_pp`), `ttm` (None unless 4 consecutive quarters), `flags: list[str]` from {`ONE_OFF_PROFIT`, `NO_OPERATING_LINE`, `PROFIT_DOWN_YOY`}.
  - `ownership_view(share_holdings: list | None, retrieved_at: str | None = None) -> dict` with `available: bool`, `periods: list[str]` (newest first, max 4), `series: {promoters|fii|dii|mutual_funds: {values, delta_pp, trend, comparable}}`, `pledge: {value, note}`.
  - `tag_news(articles: list[dict]) -> list[dict]` adding `tags: list[str]`, `important: bool`, `kind` (keeps incoming `kind`, default `"headline"`).
  - `red_flags(earnings: dict, ownership: dict, news: list[dict]) -> list[dict]`; each flag `{id, code, severity: "CRITICAL"|"WARNING", confirmed: bool, subject, message, evidence_key, as_of}`; `id` = `f"{code}:{n}"` (n from 1, per code).
  - `investor_summary(earnings, ownership, news, flags) -> dict` — compact, `len(json.dumps(...)) <= 1200`.

Rules pinned by spec: STALE when `age_days > stale_after_days`; tags `results, management, rating, legal, deal, capital, governance`; `important` for results, management, rating (downgrade), governance, legal; trend flat within ±0.25 pp; CRITICAL+confirmed only for: governance/legal tag on `kind == "filing"`, `PROMOTER_STAKE_DOWN` (≥ 1 pp) or `PLEDGE_UP` across two adjacent quarter labels (3 months apart) of the same series; otherwise same code as `WARNING`, `confirmed: False`. `ONE_OFF_PROFIT` (net > operating), `PROFIT_DOWN_YOY` (only vs same quarter one year earlier), `NO_OPERATING_LINE` are always WARNING. Upstox categories map `promoters`, `fii`, `other_dii`→`dii`, `mutual_funds`.

- [ ] **Step 1: Write failing tests** in `tests/test_investor_analysis.py`:
  - `test_fresh_quarter` — latest period 60 days before `today` → `data_state == "FRESH"`, `age_days == 60`, `publication_at is None`, `publication_note == "not supplied by source"`.
  - `test_stale_quarter` — 136 days → `"STALE"`; 135 days → `"FRESH"`.
  - `test_missing_quarterly_is_not_zero` — `[]` → `data_state == "MISSING"`, `latest is None`, `yoy == {}` (no zeros anywhere).
  - `test_bank_without_operating_line` — `operating_profit_cr=None` → `"NO_OPERATING_LINE"` in flags, `latest["operating_margin_pct"] is None`.
  - `test_one_off_profit_flag` — net 120 > operating 100 → `"ONE_OFF_PROFIT"`.
  - `test_profit_down_needs_year_ago` — only QoQ drop → no `PROFIT_DOWN_YOY`; with same-quarter-last-year higher → present.
  - `test_ownership_adjacent_quarters_critical` — promoters 50.0 (Sep 2026) vs 51.2 (Jun 2026) → flag `PROMOTER_STAKE_DOWN` severity `CRITICAL`, `confirmed is True`.
  - `test_ownership_non_adjacent_is_warning` — "Mar 2026" vs "Sep 2025" → same code, `WARNING`, `confirmed is False` (Review Focus 2).
  - `test_governance_headline_unconfirmed` — "Auditor resigns" with `kind="headline"` → `WARNING`; with `kind="filing"` → `CRITICAL`.
  - `test_multiple_governance_flags_have_unique_ids` — two governance filings → ids `GOVERNANCE:1`, `GOVERNANCE:2`.
  - `test_summary_size` — worst-case inputs → `len(json.dumps(investor_summary(...))) <= 1200`.
- [ ] **Step 2:** Run `.\.venv\Scripts\python.exe -m pytest tests/test_investor_analysis.py -v` → FAIL (module missing).
- [ ] **Step 3:** Implement the five functions with the signatures above. No I/O, no imports from engine.
- [ ] **Step 4:** Re-run → PASS.
- [ ] **Step 5:** Commit (if git) "feat: deterministic investor analysis functions".

### Task 2: Gate settings, schema 15 and verdict persistence

**Files:**
- Create: `backend/investor_gate.py` (persistence part)
- Modify: `backend/core.py:25` (`SCHEMA_VERSION = 15`) and the migration chain after the `< 14` block (`core.py:179-182`)
- Modify: `tests/test_workstation_activity.py:37`, `tests/test_workstation_features.py:263` (14 → 15)
- Test: `tests/test_investor_gate.py`

**Interfaces:**
- Produces:
  - `SCHEMA: str` creating `investor_gate_verdicts(id INTEGER PRIMARY KEY, symbol TEXT NOT NULL, issuer TEXT, verdict TEXT NOT NULL CHECK(verdict IN ('PASS','HOLD','INSUFFICIENT_DATA')), data_state TEXT NOT NULL CHECK(data_state IN ('FRESH','STALE','MISSING')), threshold_days INTEGER NOT NULL, reporting_period_end TEXT, publication_at TEXT, source_retrieved_at TEXT, reasons TEXT NOT NULL, flags TEXT NOT NULL, original_reviews TEXT NOT NULL, forced TEXT, candidate_id TEXT, research_id TEXT, evaluated_at INTEGER NOT NULL, expires_at INTEGER NOT NULL)` + index on `(symbol, evaluated_at DESC, id DESC)`.
  - `PASS_TTL_SECONDS = 300`.
  - `class GateSettings(BaseModel)`: `stale_after_days: int = Field(135, ge=30, le=365)`, `extra="forbid"`.
  - `load_gate_settings(store) -> GateSettings`; `save_gate_settings(store, settings: GateSettings) -> None` (audits `investor_gate_settings_applied`).
  - `record_verdict(conn, *, symbol: str, issuer: str | None, result: dict, original_reviews: dict, forced: dict | None, threshold_days: int, now: int, candidate_id: str | None = None, research_id: str | None = None) -> int`.
  - `latest_verdict(conn, symbol: str) -> sqlite3.Row | None`.

- [ ] **Step 1: Failing tests:** `test_schema_15_migration_with_backup` (DB at user_version 14 with an `orders` table → `Store()` creates a `pre-schema-15` backup in the backups dir and table exists, version 15); `test_settings_default_and_bounds` (default 135; 29 and 366 raise `ValidationError`; save then load returns 200; audit row written); `test_record_and_latest_verdict` (two records, latest returns the newer; `original_reviews` and `forced` round-trip as JSON).
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement; add a `< 15` migration block executing `investor_gate.SCHEMA` then `PRAGMA user_version=15`; update the two existing asserts to 15.
- [ ] **Step 4:** Run `tests/test_investor_gate.py tests/test_workstation_activity.py tests/test_workstation_features.py -v` → PASS.
- [ ] **Step 5:** Commit "feat: schema 15 investor gate verdicts and settings".

### Task 3: Gate evaluation and Critical Review flag schema

**Files:**
- Modify: `backend/investor_gate.py` (evaluation part)
- Modify: `backend/engine.py` (Critical Review uses `CriticalReview`)
- Test: `tests/test_investor_gate.py`

**Interfaces:**
- Consumes: `engine.Review`; flags from Task 1.
- Produces:
  - `class FlagReview(BaseModel)`: `code: str (≤40)`, `issue: str (≤200)`, `evidence: list[str] (≤4)`, `assessment: str (≤300)`, `status: Literal["RESOLVED","UNRESOLVED"]`.
  - `class CriticalReview(Review)`: `flag_reviews: list[FlagReview] = Field(default_factory=list, max_length=6)`. Its JSON schema lists `flag_reviews` in `required` (strict providers) while the validator accepts it absent.
  - `GENERIC_ASSESSMENTS: tuple[str, ...]` containing at least `"no major concerns"`, `"not significant"`, `"nothing material"`, `"n/a"`, `"looks fine"`, `"no concern"`.
  - `evaluate_gate(analysis: dict, critical_review: Review | None, visible: set[str]) -> dict` → `{verdict, data_state, reasons: list[str], flags: list[dict], warnings: list[str], reporting_period_end, publication_at, source_retrieved_at}`; each assessed flag adds `addressed: bool`, `status`, `rejection_reason`.
  - `forced_override(original: Review | None, result: dict) -> dict | None` → `{"forced_role": "Critical Review", "original_decision", "forced_decision": "HOLD", "reason"}` or None when PASS.

Rules: addressed iff entry `code == flag["id"]`, used once (first match only), `evidence` ⊆ `visible` and non-empty, `len(assessment) >= 40`, no generic phrase (case-insensitive substring), and assessment mentions `flag["subject"]` (case-insensitive). Unaddressed → `UNRESOLVED`. Verdict: `MISSING`→`INSUFFICIENT_DATA`; `STALE`→`HOLD`; any `CRITICAL` & `confirmed` & `UNRESOLVED`→`HOLD`; else `PASS`. Unaddressed WARNING → `warnings` only. Stale reason text: `"Consolidated quarterly income statement ends {period} ({age} days old; limit {n})"`; missing: `"Consolidated quarterly income statement unavailable"`.

- [ ] **Step 1: Failing tests** (the operator's eight, gate-level): `test_gate_fresh_passes`, `test_gate_stale_holds_and_names_statement`, `test_gate_missing_quarterly_insufficient`, `test_gate_multiple_flags_each_required` (two CRITICAL, one addressed → HOLD naming the other), `test_gate_one_unresolved_critical_blocks` (status UNRESOLVED explicitly → HOLD), `test_gate_all_flags_addressed_passes`, `test_gate_generic_assessment_rejected` ("No major concerns here at all, all good overall fine." → unresolved), `test_gate_unknown_or_duplicate_codes_ignored` (Review Focus 3), `test_gate_warning_unaddressed_only_warns`, `test_critical_review_schema_accepts_missing_flag_reviews` (validate JSON without the field → ok, empty list).
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement; in `Engine.review`, when `role == "Critical Review"` parse with `CriticalReview` and use its schema in `review_schema(...)`; raise `max_tokens` by `min(240, 60 * len(flags))` for Critical Review only.
- [ ] **Step 4:** Run `tests/test_investor_gate.py tests/test_upstox_engine.py tests/test_p0_fixes.py -v` → PASS.
- [ ] **Step 5:** Commit "feat: deterministic stale and governance gate evaluation".

### Task 4: Evidence builder, prompts and cloud projection

**Files:**
- Modify: `backend/engine.py` (`ROLES` text, common prompt, `Engine.evidence` gather at `:344`, fundamental block at `:403`, visibility at `:262`)
- Modify: `backend/external_evidence.py` (`cloud_bundle`)
- Test: `tests/test_investor_evidence.py`

**Interfaces:**
- Consumes: Task 1 functions; `load_gate_settings`.
- Produces: `Engine.evidence(...)` return dict gains top-level `"investor_analysis": {"earnings", "ownership", "news", "red_flags", "summary"}`; `refs["fundamental"]["earnings"]` only when `refs["fundamental"]` already exists; `refs["ownership"]`; news articles carry `tags/important/kind` (filings merged from intelligence get `kind="filing"`); `refs["red_flags"]` omitted when empty. Fundamental Research visible keys add `ownership`. New fetch failures go to `issues["earnings"]` / `issues["ownership"]`.

Prompt additions (one sentence each): News — "Verified filings outweigh headlines; a headline alone is a lead, not a fact; address every item marked important." Fundamental Research — "Compare with the same quarter a year earlier, treat flagged one-off profit as low quality, state the period end date, and treat ownership trend as context, not a signal." Critical Review — "For every red flag return a flag_reviews entry with its exact id, cited evidence keys, a specific assessment and RESOLVED or UNRESOLVED; state the age of the oldest input." Common — "Never call a stock cheap, expensive, a buy or a sell; report what the evidence shows."

- [ ] **Step 1: Failing tests** with stubbed `market.get`/`cached` (copy stub style from `tests/test_upstox_engine.py`): `test_evidence_adds_ownership_earnings_flags`; `test_quarterly_alone_does_not_create_fundamental` (no yearly rows, no ratios, quarterly present → `"fundamental" not in refs`); `test_quarterly_fetch_failure_is_missing` (raise 429 → `investor_analysis.earnings.data_state == "MISSING"`, `"earnings" in issues`, no exception — Review Focus 4); `test_fundamental_role_sees_ownership`; `test_approve_citing_only_ownership_rejected` (Fundamental Research APPROVE with evidence `["ownership"]` → `ProviderError` via existing validate); `test_cloud_bundle_projects_new_fields_without_summaries`; `test_only_two_new_upstox_calls_and_cached` (second evidence call issues zero new requests for those keys).
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run new file plus `tests/test_ai_router_chart.py tests/test_independent_research.py tests/test_workstation_activity.py -v` → PASS.
- [ ] **Step 5:** Commit "feat: investor evidence for specialists".

### Task 5: Run the gate in engine and research flows

**Files:**
- Modify: `backend/engine.py` (`evaluate_candidate`, after clarification `:486`, approval at `:506`, reason/outcome `:510-517`)
- Modify: `backend/research.py` (stage/supported computation `:509-525`, sources)
- Test: `tests/test_investor_gate_flow.py`

**Interfaces:**
- Consumes: `evaluate_gate`, `forced_override`, `record_verdict`, `load_gate_settings`.
- Produces: `approved = unanimous(...) and gate["verdict"] == "PASS"`; new outcome code `"INVESTOR_GATE"` with reason `"Investor gate: " + "; ".join(reasons)`; `payload["investor_gate"] = gate`; `decisions.reports` keep the original LLM reports (Critical Review entry gains `"gate": {verdict, reasons}` and `"forced_decision"` when overridden); one `record_verdict` per evaluation with `candidate_id` or `research_id`; audit `investor_gate_passed` / `investor_gate_blocked` with symbol, verdict, reasons. Research: a non-PASS gate excludes Critical Review from `supported`, appends the reason to `summary`, adds `sources["investor_gate"]`.

- [ ] **Step 1: Failing tests:** `test_llm_approve_despite_failed_gate` (all five stubbed APPROVE, stale data → action `HOLD`, outcome `INVESTOR_GATE`, verdict row with `original_reviews["Critical Review"]["decision"] == "APPROVE"` and `forced["forced_decision"] == "HOLD"`, `decisions.reports` Critical Review verdict still `BUY`, no orders, audit `investor_gate_blocked`); `test_gate_pass_allows_consensus` (fresh, no flags → action `BUY`, verdict PASS with `expires_at == evaluated_at + 300`); `test_research_records_gate_and_excludes_critical_review`.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run new file plus `tests/test_upstox_engine.py tests/test_p0_fixes.py tests/test_independent_research.py tests/test_rotation.py -v` → PASS.
- [ ] **Step 5:** Commit "feat: enforce investor gate before consensus".

### Task 6: Enforce at the paper commit path

**Files:**
- Modify: `backend/investor_gate.py` (add `require_investor_gate`)
- Modify: `backend/core.py` (`commit_paper_fill` before `RiskEngine().validate` at `:522`; rejection handler near `:420` adds audit)
- Test: `tests/test_investor_gate_execution.py`

**Interfaces:**
- Produces: `require_investor_gate(conn, symbol: str, side: str, *, protective: bool, autonomous: bool, now: int) -> None` — returns immediately for `side != "BUY"` or `protective`; `autonomous` (call site passes `bool(managed) or rotation is not None`) requires latest verdict `PASS` with `expires_at > now`; otherwise (manual) raises if latest verdict exists and is not `PASS`. Error text starts with `"Investor gate:"` and includes the stored reasons. Rejections flow through the existing ValueError path (`paper_order_rejections`, `execution_intents`) and add audit `investor_gate_order_blocked`.

- [ ] **Step 1: Failing tests:** `test_paper_buy_blocked_by_forced_hold` (latest verdict HOLD → manual `execute` BUY raises, rejection row + audit row, no order); `test_autonomous_buy_requires_fresh_pass` (no verdict → rejected; PASS expired by 1 s → rejected — Review Focus 5; fresh PASS → filled); `test_manual_buy_no_verdict_unchanged`; `test_manual_buy_old_failed_verdict_still_blocks` (HOLD 3 days old → blocked); `test_venue_specific_verdict` (HOLD on `INFY` blocks `INFY`, not `BSE:INFY` — Review Focus 1); `test_protective_sell_never_gated` (HOLD verdict + emergency stop → protective SELL fills); `test_manual_sell_never_gated`; `test_rotation_cancel_never_gated` (POST `/api/portfolio/rotations/{id}/cancel` succeeds with HOLD verdict); `test_core_execute_refuses_buy_without_pass` (future-live hook contract).
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run new file plus `tests/test_api.py tests/test_holdings.py tests/test_rotation.py tests/test_cash_equity_costs.py tests/test_workstation_features.py -v` → PASS.
- [ ] **Step 5:** Commit "feat: investor gate in paper commit path".

### Task 7: API routes and Buddy

**Files:**
- Modify: `backend/investor_analysis.py` (add `router = APIRouter()` and route functions; or a sibling `investor_routes.py` — builder's choice, one file)
- Modify: `backend/app.py` (mount router beside existing `include_router` calls `:181-197`)
- Modify: `backend/buddy.py` (`company_card` `:287`)
- Test: `tests/test_investor_routes.py`

**Interfaces:**
- Produces: `GET /api/investor-analysis/{symbol}` → `{symbol, issuer, blocked, investor_analysis, gate: latest verdict or null, sources}`; `GET /api/investor-gate/settings` → `GateSettings`; `PUT /api/investor-gate/settings` (JSON, audited). All use `localhost_settings`. Route uses the same cache keys as Task 4. `company_card` adds `investor: {red_flags, ownership_trend}` from `research_cache` only (no Upstox call; omitted when uncached).

- [ ] **Step 1: Failing tests:** `test_route_origin_forbidden` (cross-site origin → 403); `test_route_held_issuer_blocked` (`blocked: true`, no analysis); `test_route_fixture_mode_unavailable_without_network` (MockTransport asserting zero calls); `test_gate_settings_put_validates` (29 → 422; 200 → stored + audit); `test_buddy_card_uses_cache_only` (empty cache → no `investor` key, zero market calls).
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run new file plus `tests/test_discovery_buddy.py tests/test_api.py -v` → PASS.
- [ ] **Step 5:** Commit "feat: investor analysis API and buddy fields".

### Task 8: Investor analysis card (UI)

**Files:**
- Create: `backend/static/investor-analysis.js`
- Modify: `backend/static/index.html` (new `<section class="panel" id="chart-investor" data-views="chart" hidden>` right after `#chart-company` at `:196-203`; module `<script type="module">` after `market-board.js`)
- Modify: `backend/static/terminal.css` (only if a layout rule is needed; tokens only)
- Modify: `tests/terminal.e2e.mjs` (assert the panel renders on `#chart`)

**Interfaces:**
- Consumes: `GET /api/investor-analysis/{symbol}`; `nexus:instrument` event; `NexusStore.registerPoller` is not needed (refresh on instrument change and a manual Refresh button).
- Produces: card per spec §5 sketch — Earnings, Ownership, Filings & news (important first, tag chips, filing/headline label), Red flags (severity, confirmed/unconfirmed), Gate line (verdict, reasons, threshold, data as-of, "publication date not supplied by source"). Unknown → "unavailable". Links only `https:` (validate with `new URL` in try/catch). `role="status"` for the gate line.

- [ ] **Step 1:** Add the e2e assertion (`#chart-investor` visible after selecting the fixture symbol; contains text "Investor analysis") → run `npm run test:e2e` with `NEXUS_SCREENSHOTS_ONLY` unset → FAIL.
- [ ] **Step 2:** Implement panel and module.
- [ ] **Step 3:** Run `npm run test:e2e` → PASS; open `http://127.0.0.1:8001/#chart` in dark and light theme and confirm no console errors and no horizontal overflow at 1366 px.
- [ ] **Step 4:** Commit "feat: investor analysis card".

### Task 9: Documentation, attribution and full verification

**Files:**
- Create: `docs/INVESTOR_ANALYSIS.md` (rule → trader-skill origin → Indian adaptation table; mandatory gates §9/§10; endpoints; limitations: no Upstox filing timestamps, Stage 3 sources absent)
- Modify: `THIRD_PARTY_NOTICES` (trader-skill, MIT, © 2026 Jake Schincariol, commit `5189e79b9a480755a3733ac9713f5353981dbe18`, "rules and methods adapted; no source code copied", full MIT permission notice)
- Modify: `REQUIREMENTS_AUDIT.md` (new dated ledger rows), `CHANGELOG.md`, `PROJECT_STATUS.md`, `TEST_REPORT.md`, `docs/superpowers/specs/...design.md` status line → "Implemented"

- [ ] **Step 1:** Write the docs above.
- [ ] **Step 2:** Run `.\.venv\Scripts\python.exe -m pytest -q` → all pass; record counts and the baseline difference in `TEST_REPORT.md`.
- [ ] **Step 3:** Run `npm run test:e2e` → pass; record.
- [ ] **Step 4:** Confirm `GET /api/health` still reports `live_execution_enabled: false`.
- [ ] **Step 5:** Commit "docs: investor analysis stage 1".
