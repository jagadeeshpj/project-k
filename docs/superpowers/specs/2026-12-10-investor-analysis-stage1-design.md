# Investor analysis — Stage 1 design

Date: 2026-12-10 · Status: Implemented (Stage 1), 2026-12-10 · Project: NEXUS PRO (project-k)

## Intent

The operator wants the logic of the MIT-licensed **trader-skill** pack
(github.com/jakeschincariol/trader-skill, commit 5189e79) adapted to the
Indian market and built into NEXUS PRO, so that the five specialist agents
analyse better. trader-skill is US-only (SEC, Congress filings, NYSE, Alpaca),
so its scripts are not reused; its **rules and methods** are.

The operator chose a staged build:

1. **Stage 1 (this document):** upgrade the agents' analysis with trader-skill
   rules, using only data NEXUS already receives from Upstox, and show the
   same analysis in one "Investor analysis" card so the operator sees what the
   agents saw.
2. Stage 2 (later design): screener, budget, rebalance and tax tools in
   Research/Portfolio.
3. Stage 3 (later design): manual file import for sources Upstox does not
   provide (SEBI insider disclosures, NSE/BSE bulk and block deals, mutual-fund
   monthly portfolios), feeding agents and screens.

## Goals

- Agents receive richer, pre-computed, deterministic analysis instead of raw
  rows: comparable-quarter earnings, ownership trend, tagged news, red flags,
  and the age of every input.
- Each agent's instructions carry the relevant trader-skill rules, adapted
  for India.
- The operator can open one card for any instrument and see exactly that
  analysis, with sources and dates.

## Non-goals (Stage 1)

- No new external data sources, no scraping of NSE/BSE/SEBI sites.
- No change to the unanimity rule, sizing, sessions or the live-execution
  switch. The only order-path change is the mandatory gate check in §9
  (BUY side only; protective SELLs are never blocked).
- No screener / budget / rebalance / tax UI (Stage 2).
- No change to the existing compliance-hold behaviour for "rumour /
  unverified" headlines (known over-broad; separate decision for the operator).
- Analysis data uses the existing `research_cache` via `lifecycle.cached`.
  The only schema change is one additive table for gate verdicts (§9,
  schema 15), through the existing backup-before-migration flow.

## Anti-goals (would be a failure even if it works)

- Agents approve more easily on weaker evidence. The new data may only add
  context, flags and reasons to HOLD/REJECT; it never replaces a role's
  required evidence key.
- Any buy/sell/"cheap" language in deterministic output or new prompt text.
- Exceeding the Upstox read budget or slowing the scanner.
- Prompt growth that breaks the local Qwen2.5 3B model (context/latency).
- Breaking the existing 152 pytest tests or the Playwright routes.

## Constraints found in the code

- Evidence is built in `Engine.evidence` (`backend/engine.py:333`). It already
  fetches 5-minute candles, Upstox news (72 h / 7 days), yearly consolidated
  income statement and key ratios, and correlated public intelligence.
- `investment.financial_series` already computes YoY growth, margins, diluted
  EPS, cash conversion for yearly data and supports quarterly income
  statements (`financial_evidence(..., "quarterly")`).
- Shareholding (`/v2/fundamentals/{isin}/share-holdings`) is only ingested as
  intelligence events when a category moves ≥ `ownership_delta_pp`
  (`intelligence_sources.fundamental_items`). Categories seen: `promoters`,
  `fii`, `other_dii`, `mutual_funds`. Whether a pledge category exists in the
  Upstox response is unverified.
- Each role sees only its required key plus up to two `public_intelligence`
  items (`engine.py:262`); Critical Review sees everything.
- Cloud models only receive an allowlisted projection (`external_evidence.cloud_bundle`).
- Company panel in the UI: `#chart-company` in `backend/static/index.html:196`
  (Trading Terminal → Chart & Execution), rendered by `market-board.js`.
- Settings/mutating routes use `upstox_routes.localhost_settings`.

## Approaches considered

| | Approach | Trade-off |
|---|---|---|
| A | Agent upgrades only, no new screen | Fastest, but the operator cannot see or audit what changed |
| B | Full "Investor Desk" workspace, every skill a panel | Most complete; very large; several panels empty without new data sources |
| **C (chosen)** | Staged: Stage 1 = agent upgrades + one Investor analysis card; Stage 2 tools; Stage 3 data import | Biggest analysis gain first, each stage usable alone, nothing waits on missing data |

The operator picked C.

## Design

> **Mandatory controls (operator decision, 2026-12-10):** the stale-data and
> governance rules are enforced in deterministic Python, not left to
> instructions. See §9. Where §1–§8 and §9 differ, §9 wins.

### 1. New module `backend/investor_analysis.py` (deterministic, no AI, no I/O)

Pure functions over Upstox payloads already fetched elsewhere, so they are
unit-testable with fixtures.

- `earnings_view(quarterly_rows, yearly_rows, today)` — from `financial_series` rows:
  - latest quarter and **same quarter one year earlier**: revenue, operating
    profit, net profit, operating and net margin, YoY % (trader-analyst
    "compare like with like"); quarter-on-quarter shown but labelled seasonal;
  - trailing-twelve-month revenue and net profit when four quarters exist;
  - flags: `one_off_profit` (net profit > operating profit),
    `no_operating_line` (banks/NBFCs: blank, never zero), `profit_down_yoy`;
    (cash-conversion flag deferred to Stage 2 — it needs a third Upstox fetch);
  - `period_end` and `age_days`; `stale` when the latest quarter ended more
    than 135 days ago (Indian quarterly results are due within 45 days, annual
    within 60; 135 = one missed quarter).
- `ownership_view(share_holdings, today)` — last up to 4 periods for
  promoters, FII, DII, mutual funds: percentages, quarter deltas, trend
  label (rising / falling / flat at ±0.25 pp), and pledge if the payload
  carries it (else "not reported"). Language: "held more at X than at Y",
  never "bought" (trader-copycat rule).
- `tag_news(articles, filings)` — tag each item (keyword rules, India-adapted
  from trader-news 8-K items / SEBI LODR Reg 30 categories): `results`,
  `management` (CEO/CFO/director/KMP change), `rating`, `legal`
  (SEBI order, litigation, penalty), `deal` (order win, acquisition, merger),
  `capital` (QIP, rights, buyback, dividend, split, bonus), `governance`
  (auditor resignation, default, fraud, forensic, pledge). `important=True`
  for results, management, rating downgrade, governance, legal. `kind` =
  `filing` (verified disclosure from intelligence) or `headline`.
- `red_flags(earnings, ownership, news)` — list of `{code, message, source, as_of}`:
  promoter stake down ≥ 1 pp in a quarter; pledge up; one-off profit;
  profit down YoY; any `governance` or `legal` tag;
  stale financials. Codes are stable strings for tests and cloud projection.
- `summary(...)` — one compact dict combining the above plus `data_age`
  per input, sized for the 3B model (target ≤ 1,200 characters JSON).

### 2. Evidence builder changes (`Engine.evidence`)

- Additional cached fetches, run in the same `asyncio.gather`:
  quarterly consolidated income statement (reuse key
  `financial:{isin}:income-statement:quarterly`, TTL 1800 s) and
  share-holdings (key `shareholding:{isin}`, TTL 21,600 s).
- Add `refs["fundamental"]["earnings"]` (from `earnings_view`) only when
  `refs["fundamental"]` already exists from yearly rows or ratios. Quarterly
  data alone never creates the `fundamental` key, so it cannot newly satisfy
  Fundamental Research's required evidence. The existing yearly rows stay.
- New evidence key `refs["ownership"]` (from `ownership_view`).
- News articles gain `tags`, `important`, `kind`.
- New key `refs["red_flags"]` (list; empty list is omitted).
- Visibility: Fundamental Research additionally receives `ownership`;
  Critical Review already receives all keys. Required keys
  (`REQUIRED_EVIDENCE`) are unchanged, so no role can APPROVE on `ownership`
  or `red_flags` alone.
- Runs in both paths: live sessions and independent research
  (`historical` set). Independent research reviews current conditions on
  completed candles, not past-date replay, and already fetches today's
  statements and news; the new fetches are cached (6 h / 30 min) and reviews
  are rationed, so the read cost is bounded. Backtests/walk-forward are
  untouched. (Builder's call, recorded here.)
- Failures of the new fetches never block a review; they are reported under
  `issues` like existing evidence.
- `external_evidence.cloud_bundle`: add ownership percentages/deltas (public
  shareholding data), earnings numbers and flags, red-flag codes and
  messages; news tags only (no summaries, as today).

### 3. Agent instruction changes (`ROLES` text in `engine.py`)

Short additions (one sentence each, to protect the 3B model):

- **News:** verified filings outweigh headlines; a headline alone is a lead,
  not a fact; address every item marked important.
- **Fundamental Research:** compare against the same quarter a year earlier;
  treat flagged one-off profit as low quality; state the period end date;
  consider ownership trend as context, not a signal.
- **Critical Review:** address every red flag by code; state the age of the
  oldest input used; HOLD when financials are flagged stale.
- **Momentum, Quantitative:** unchanged.

The common prompt gains: "Never call a stock cheap, expensive, a buy or a
sell; report what the evidence shows."

### 4. API

`GET /api/investor-analysis/{symbol}` (new router in
`backend/investor_analysis.py`, mounted in `app.py`, guarded by
`localhost_settings`). Resolves venue like other routes (`INFY` = NSE,
`BSE:INFY`), uses the same cached fetches as the evidence builder (shared
cache keys, so opening the card does not double Upstox calls), returns
`summary(...)` plus source URLs and `retrieved_at`. Respects compliance
holds: a held issuer returns `{"blocked": true}` with no data, like
`Engine.evidence`. Works in fixture mode with an empty/"unavailable" body.

### 5. UI: "Investor analysis" card

New panel directly below `#chart-company` in Trading Terminal → Chart &
Execution (`data-views="chart"`), new module `backend/static/investor-analysis.js`
loaded after `market-board.js`, refreshing on `nexus:instrument`.

```
Investor analysis · TATAPOWER · NSE          data as of Sep 2026 (72 days)
Earnings   Q2 FY27 vs Q2 FY26   Revenue +12.4%  Net profit +8.1%  Op margin 18.2% (−0.6 pp)
           TTM revenue ₹63,210 cr · one-off profit: no
Ownership  Promoters 46.9% (flat) · FII 9.8% (▲0.6) · DII 15.2% (▼0.3) · MF 6.1% (▲0.4) · pledge: not reported
Filings & news   [important][results] Q2 results filed · 12 Nov   (filing)
                 [deal] Order win … · 18 Nov   (headline)
Red flags  none     — or —   ⚑ PROMOTER_STAKE_DOWN  Promoters held 1.2 pp less at Sep than at Jun
```

Uses existing CSS tokens and the `table`/`node` helpers pattern; no new
colours. Unknown values show "unavailable", never zero. Light and dark
themes both use variables (no hard-coded hex).

### 6. Buddy

`Buddy.company_card` includes `red_flags` and the ownership trend line so
chat answers can mention them, computed only from values already in
`research_cache` (the shared cache keys above). It never triggers an Upstox
fetch; when nothing is cached the fields are omitted. No new Buddy intent.
(Builder's call, recorded here.)

### 7. Docs and attribution

- `THIRD_PARTY_NOTICES`: add trader-skill (MIT, Jake Schincariol) with commit.
- `docs/INVESTOR_ANALYSIS.md`: what each rule came from (skill → Indian
  adaptation), endpoints, limitations (Upstox shareholding has no filing
  timestamps; Stage 3 sources absent).

### 8. Tests

- `tests/test_investor_analysis.py`: unit tests for each pure function using
  small fixtures (bank with no operating line, one-off profit, promoter drop,
  stale quarter, tag rules, empty payloads).
- Evidence test: with stubbed market responses, `Engine.evidence` contains
  `ownership`, `fundamental.earnings`, tagged news, `red_flags`; Fundamental
  Research's visible keys include `ownership`; required-key rule unchanged
  (an APPROVE citing only `ownership` is rejected).
- `cloud_bundle` test: new fields projected, no summaries/raw rows leaked.
- Route test: origin 403, held issuer blocked, fixture mode returns
  unavailable without network.
- Whole existing suite stays green; `npm run test:e2e` route check includes
  the new panel.

### Prerequisite

This copy has no `.venv` or `node_modules`. Before code changes: create the
venv, install `requirements.txt`, `npm ci`, and record a baseline pytest run.

### 9. Mandatory deterministic gates (operator decision)

The operator required these rules to be enforced in code, independent of any
LLM decision. They live in `backend/investor_gate.py` (pure functions plus
one persistence helper).

**9.1 Stale financial data gate**
- Inputs: `earnings_view` result. `STALE` when the latest quarterly period
  ended more than 135 days (≈ 4.5 months) before the evaluation date (IST).
- No quarterly data at all (missing, failed fetch, unparseable) =
  `INSUFFICIENT_DATA`. Missing is never treated as zero or as fresh.
- Verdict codes: `PASS`, `HOLD` (stale), `INSUFFICIENT_DATA` (missing).
  The verdict message names the stale or missing statement and its period
  end, e.g. "Consolidated quarterly income statement ends 2026-06-30
  (163 days old)".
- Any non-PASS verdict forbids a Critical Review approval and any investment
  or BUY approval for that symbol.
- (Builder's call, flagged for the operator: missing quarterly data blocks
  approval. If Upstox lacks quarterly statements for many listings, fewer
  stocks will be eligible.)

**9.2 Governance red-flag gate**
- Red-flag codes from `red_flags()` carry a severity. **Critical:** any
  `governance` tag (auditor resignation, default, fraud, forensic audit),
  `legal` tag (SEBI order, penalty, litigation), `PLEDGE_UP`,
  `PROMOTER_STAKE_DOWN` (≥ 1 pp in a quarter). **Non-critical:**
  `ONE_OFF_PROFIT`, `PROFIT_DOWN_YOY`, `NO_OPERATING_LINE`.
- When red flags exist, Critical Review's response must include
  `flag_reviews`: one entry per flag code with `code`, `issue`, `evidence`
  (cited visible evidence keys), `assessment`, `status`
  (`RESOLVED` | `UNRESOLVED`).
- A flag counts as addressed only if: its code matches exactly; `evidence`
  cites at least one key visible to the reviewer; `assessment` is at least
  40 characters and is not a generic phrase (deny-list such as "no major
  concerns", "not significant", "nothing material", "n/a", "looks fine",
  plus assessments that do not mention the flag's subject). Not addressed =
  treated as `UNRESOLVED`.
- Any critical flag that is `UNRESOLVED` (stated or by failing the checks)
  blocks approval. Non-critical flags must still be addressed; if not, the
  gate records a warning but does not block.
- 2026-12-10 user decision: confirmed CRITICAL flags cannot be cleared by AI
  review; only fresh data clears them. A confirmed critical flag forces `HOLD`
  even when addressed and `RESOLVED` (the review is still validated and
  recorded for audit); the flag stops blocking only when a later evaluation
  no longer produces it. Warnings and unconfirmed critical flags are unchanged.
- `flag_reviews` is optional in the schema. A missing or malformed entry is
  **not** a validator failure (no router retry, so no extra AI requests);
  the gate simply treats it as unresolved. `max_tokens` for Critical Review
  grows by 60 per flag, capped at +240.

**9.3 Where the gates run and why they cannot be bypassed**
- `evaluate_gate(evidence, critical_review)` runs in
  `Engine.evaluate_candidate` and in research review stage computation,
  **after** the five reviews and **before** `unanimous()` / final approval.
- On a non-PASS verdict, the stored Critical Review report keeps its original
  verdict and gains `forced_decision: "HOLD"` and `gate` (with the gate
  reason); the forced HOLD is what `unanimous()` sees, so it fails and the existing five-agent requirement is
  preserved unchanged.
- The verdict is written to new table `investor_gate_verdicts`
  (symbol, issuer, verdict, reasons JSON, flags JSON, evaluated_at, expires_at,
  candidate/research id) and to `audit_log` (`investor_gate_blocked` /
  `investor_gate_passed`).
- **Execution check:** `core.commit_paper_fill` (the single commit path for
  manual, autonomous and rotation BUYs) calls `require_investor_gate()`:
  - autonomous and rotation BUYs require a `PASS` verdict for that symbol,
    evaluated within the approval freshness window, and are also blocked by a
    non-`PASS` latest verdict on any other venue of the same issuer (ISIN), at
    any age (rotation checks this in `approval()`, before the SELL leg);
  - manual BUYs are blocked by any non-`PASS` latest verdict for the symbol or
    its ISIN on any venue, regardless of age (§10.5); with no verdict at all
    for the symbol, manual BUYs are also blocked (user decision 2026-12-11,
    supersedes the earlier "unchanged" rule);
  - SELLs, including protective exits under emergency stop, are never gated.
  A rejection raises the existing `ValueError` path, so it lands in
  `paper_order_rejections` and `execution_intents` like other rejections,
  plus an `audit_log` entry.
- Future live execution: `require_investor_gate()` is the documented,
  mandatory pre-commit hook. Any future broker path must call it; a test
  asserts `core.execute` refuses a BUY without a passing verdict.

**9.4 Tests (in addition to §8)**
Fresh financial data → PASS; stale → HOLD with named statement; missing
quarterly → INSUFFICIENT_DATA (not zero); multiple governance flags each
required; one unresolved critical flag blocks; all flags addressed → PASS;
generic "no major concerns" assessment → unresolved; LLM returns APPROVE
despite failed gate → stored decision HOLD, `unanimous()` false, no order;
paper `execute` BUY with forced HOLD → rejected, rejection row and audit
entry written; protective SELL still allowed; schema 15 migration from 14
with backup (update the two tests that assert `user_version == 14`).

**9.5 Constraints kept**
No extra AI requests (gate is post-hoc), same Upstox fetches and cache TTLs,
five-agent architecture and `REVIEW_REQUEST_SLOTS` unchanged. Documented in
`docs/INVESTOR_ANALYSIS.md` and the requirements audit.

### 10. Approval refinements (operator, 2026-12-10) — binding

1. **Data states.** `earnings_view` returns `data_state` ∈ `FRESH` | `STALE` |
   `MISSING`. Gate mapping: FRESH → no stale block; STALE → `HOLD`;
   MISSING → `INSUFFICIENT_DATA`. Missing is never zero or healthy.
2. **Configurable threshold.** New settings key `investor_gate`
   (`stale_after_days`, default 135, allowed 30–365), read by the gate; GET/PUT
   `/api/investor-gate/settings` (localhost-guarded, audited). Every verdict
   records `reporting_period_end`, `publication_at` (Upstox does not supply
   it → stored as null with "not supplied by source", never guessed) and
   `source_retrieved_at` (cache timestamp).
3. **Reliable critical flags.** A flag is `CONFIRMED_CRITICAL` only with
   reliable evidence and comparable periods:
   - governance/legal: only from verified filings/disclosures
     (`kind == "filing"`, verified intelligence evidence); headline-only
     matches become non-critical `UNCONFIRMED` warnings;
   - `PROMOTER_STAKE_DOWN` / `PLEDGE_UP`: only across two adjacent reported
     quarter periods of the same series;
   - `PROFIT_DOWN_YOY`: only against the same quarter one year earlier.
   Non-comparable or unverified signals are recorded as warnings, never as
   critical blocks.
   2026-12-10 user decision: confirmed CRITICAL flags cannot be cleared by AI
   review; only fresh data clears them.
4. **Never gated:** protective SELLs, emergency/liquidation exits, any SELL,
   order or rotation cancellation, for manual and automated operations.
   Tests assert this for manual SELL, protective exit under emergency stop,
   and rotation cancel.
5. **Manual BUY.** Blocked whenever the **latest** verdict for that
   instrument is non-PASS, regardless of age, until a newer evaluation
   passes (e.g. a focused research run). No verdict at all → blocked too
   (user decision 2026-12-11: fail closed, same as autonomous). Enforced in `core.commit_paper_fill`, the single commit path
   used by every UI, API and worker, so no interface can bypass it.
6. **Audit storage.** `investor_gate_verdicts` stores the complete gate
   result (state, reasons, every flag with severity and evidence, each
   `flag_reviews` entry and why it was accepted or rejected, threshold used)
   plus the **original five agent decisions verbatim**, and records any
   forced override separately (`forced_role`, `original_decision`,
   `forced_decision`, `reason`). Existing `decisions`/`research_decisions`
   rows keep the original LLM decisions; the override is not written over
   them.
7. **Migration** to schema 15 uses the existing backup-before-upgrade path
   (`recovery.backup(label="pre-schema-15")` in `Store()`).
8. **Verification:** all §9.4 tests, protective SELL, manual BUY
   restrictions, cancellation never gated, migration 14→15 with backup.
9. **Attribution.** No trader-skill source code is copied (only rules and
   methods). Attribution is still added to `THIRD_PARTY_NOTICES` and
   `docs/INVESTOR_ANALYSIS.md`; if any MIT-licensed code is ever copied, its
   copyright and permission notice is included with it.

Live trading stays disabled. Paper trading remains subject to every
existing risk gate plus these.

## Left to the builder

- Exact keyword lists for news tags (start from the categories above).
- Card layout details within the sketch and existing styles.
- Whether `earnings_view` reuses `financial_series` directly or a thin wrapper.
- Test fixture shapes (copy the Upstox shapes already used in
  `tests/test_investment.py` / `tests/test_intelligence.py`).
