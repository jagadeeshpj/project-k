# Investor Analysis (Stage 1)

Deterministic fundamentals, ownership and filings analysis for NEXUS PRO, plus mandatory gates that stop paper BUYs on stale, missing or unresolved-risk data. It informs the five-agent review. It gives no buy or sell advice and does not predict returns. Live trading stays disabled.

Design: `docs/superpowers/specs/2026-12-10-investor-analysis-stage1-design.md` (sections 9 and 10 are binding). Plan: `docs/superpowers/plans/2026-12-10-investor-analysis-stage1.md`.

Everything below describes the code on branch `feature/investor-analysis-stage1`.

## Files

| File | Role |
| --- | --- |
| `backend/investor_analysis.py` | Pure functions: `earnings_view`, `ownership_view`, `tag_news`, `red_flags`, `investor_summary`. No I/O, no clock. |
| `backend/investor_gate.py` | Settings, schema 15 table `investor_gate_verdicts`, `evaluate_gate`, `forced_override`, `record_verdict`, `latest_verdict`. |
| `backend/investor_routes.py` | `build_analysis` and the localhost API router (mounted in `backend/app.py`). |
| `backend/static/investor-analysis.js` | "Investor analysis" card. Refreshes on `nexus:instrument`; shows "unavailable" rather than zero. |
| `backend/engine.py`, `backend/research.py` | `CriticalReview` (`flag_reviews`), `gate_check`, `gate_record`. The gate runs after the reviews and before `unanimous()` is acted on. |
| `backend/core.py`, `backend/rotation.py` | `require_investor_gate` (defined in `investor_gate.py`) is called from `commit_paper_fill` and rotation `approval()`. |
| `backend/external_evidence.py` | `cloud_bundle`: the allowlisted projection sent to cloud models. |

## Rules and origins

Rules and methods are adapted from the MIT-licensed trader-skill pack (see `THIRD_PARTY_NOTICES`). No source code was copied.

| Rule | trader-skill origin | Indian adaptation |
| --- | --- | --- |
| Compare like with like: latest quarter against the same quarter one year earlier (revenue, operating profit, net profit, margins, YoY) | trader-analyst | Consolidated quarterly income statement from Upstox, amounts in crore. Comparable quarter = same quarter 12 months earlier. Quarter-on-quarter is not used for flags because Indian results are seasonal. |
| Trailing-twelve-month totals only when four consecutive quarters exist | trader-analyst | Four quarters, three months apart, in crore. Otherwise `ttm` is null. |
| Quality-of-earnings flags: `ONE_OFF_PROFIT` (net profit above operating profit), `PROFIT_DOWN_YOY`, `NO_OPERATING_LINE` (blank, never zero) | trader-analyst | Banks and NBFCs report no operating profit line, so the line is blank and flagged as a non-critical warning. |
| Ownership trend over up to four periods, wording "held more at X than at Y", never "bought" | trader-copycat | Shareholding categories promoters, FII, DII, mutual funds. Trend is flat within +/-0.25 pp. Pledge is shown only if the payload carries it, otherwise "not reported". |
| Promoter stake down 1.0 pp or more, and pledge rising, are risk flags | trader-copycat / insider-conduct rules | Promoter holding and pledged share from the quarterly shareholding pattern. Critical only across two adjacent quarter periods of the same series. |
| Tag news and filings; verified filings outrank headlines | trader-news (8-K item types) | Tags follow SEBI LODR Regulation 30 style categories: results, management, rating, legal, deal, capital, governance. Filings come from verified intelligence evidence. NSE and BSE symbols both work (`INFY` is NSE, `BSE:INFY` is BSE). Negated phrases ("no", "nil", "without") do not tag. |
| Governance and legal items are the serious red flags | trader-news | Auditor resignation or qualification, default, fraud, forensic audit, pledge invocation; SEBI order, show-cause, penalty, litigation. Critical only when the source is a filing. |
| Stale financials are not analysed as current | trader-analyst "state the data date" | Reporting period end, age in days and source retrieval time are always shown. Indian quarterly results are due within 45 days of quarter end; the 135-day default is one missed quarter. |

## Mandatory gates

The gates are plain Python, not model instructions. A model decision cannot override them.

### Data state and threshold

- `earnings_view.data_state` is `FRESH`, `STALE` or `MISSING`.
- STALE when the latest quarter ended more than `stale_after_days` before today's IST date. Default 135, allowed 30 to 365 (setting key `investor_gate`).
- MISSING covers no rows, a failed fetch, or a statement whose `units_in` is not crore. Missing is never treated as zero or fresh.
- `evaluate_gate` also re-checks age against the threshold passed in, so a cached view built with a different threshold cannot slip through.

### Verdicts

| Data state | Result |
| --- | --- |
| FRESH, no confirmed critical flag | `PASS` |
| FRESH, at least one confirmed critical flag (resolved or not) | `HOLD` |
| STALE | `HOLD` (reason names the statement, period end, age and limit) |
| MISSING | `INSUFFICIENT_DATA` |

### Flag severity

Each flag has `id` (`CODE:n`), `severity` (`CRITICAL` or `WARNING`), `confirmed`, `subject`, `message`, `evidence_key`, `as_of`.

- Non-critical by nature: `ONE_OFF_PROFIT`, `PROFIT_DOWN_YOY`, `NO_OPERATING_LINE`. They produce warnings and never block.
- `PROMOTER_STAKE_DOWN` and `PLEDGE_UP` are CRITICAL only when confirmed, meaning the two periods are exactly three months apart; otherwise WARNING.
- `GOVERNANCE` and `LEGAL` are CRITICAL only when the article `kind` is `filing`; a headline match is a WARNING.
- Only a CRITICAL and confirmed flag blocks (`HOLD`). Everything else is recorded in `warnings` unless the AI review addressed it as RESOLVED.
- Severity must be exactly `WARNING` to count as a warning. Any other value (including a missing one or different case) counts as CRITICAL. A non-bool `confirmed` makes the flag MALFORMED (blocking, critical).

### flag_reviews rules

Critical Review may return `flag_reviews`, one entry per flag. At most 6 entries are kept: the `CriticalReview` validator in `backend/engine.py` truncates the list to its first 6 (a non-list becomes empty), and the provider schema sets `maxItems: 6`. `evaluate_gate` itself has no flag-count limit. An entry counts as addressed only if all hold:

1. `code` equals the flag id exactly (for example `PLEDGE_UP:1`).
2. `evidence` is non-empty and every key is among the evidence keys the reviewer actually saw.
3. `assessment` is at least 40 characters after whitespace is normalised.
4. `assessment` contains none of the generic phrases (for example "no major concerns", "not significant", "nothing material", "n/a", "looks fine").
5. `assessment` mentions the flag `subject`.
6. `status` is `RESOLVED`. Anything else is unresolved.

Each entry is consumed by one flag only. Malformed or invalid entries never trigger a retry and never cost an extra AI request; the flag simply stays unresolved and the rejection reason is stored. With no Critical Review (deterministic or targeted research stages), every flag stays unresolved. Addressing a confirmed CRITICAL flag does not clear it (next section).

### User decision, 2026-12-10: AI cannot clear a critical flag

A confirmed CRITICAL flag cannot be cleared by AI review. Only fresh data clears it, meaning a later build in which the flag no longer fires. A valid `RESOLVED` entry is still recorded (`addressed: true`, `status: RESOLVED`), but the verdict stays `HOLD` with this reason from `backend/investor_gate.py`:

```
Confirmed critical flag {id} ({subject}) requires fresh data; AI review cannot clear it
```

If the entry is missing, invalid or not RESOLVED, the reason is `Critical flag {id} unresolved: {message}`. Both block.

### Fail-closed rules

- Stale, missing or unknown age is never `PASS`. A non-numeric, NaN or infinite age is MISSING; FRESH with no known age is MISSING; a negative age (future-dated period) is MISSING. A view that is not a dict is MISSING.
- A malformed red flag (not a dict, a non-bool `confirmed`, or a missing/non-list `red_flags`; an empty list is valid) is treated as a confirmed, unresolved CRITICAL flag with id `MALFORMED`, so it blocks.
- `record_verdict` raises `ValueError` for `PASS` with data state `STALE` or `MISSING`. Any other unknown state fails the table CHECK constraint.
- Symbols are trimmed and uppercased on write (`record_verdict`) and on lookup (`latest_verdict`, `require_investor_gate`).
- Unknown evidence visibility (`visible` is None) addresses no flag.
- News tagging scans the full title. Negation is strict: a negator (`no`, `nil`, `without`, optionally followed by `any`) suppresses a keyword only when it directly precedes it. A chain "no X or Y" continues only through `or`, `nor` or `and` between whole keyword phrases (`no dealers or fraud` does not chain, since `dealers` is not the keyword `deal`). A comma stops the chain (`no fraud, penalty` stays flagged), and `.`, `;` and `:` always stop it.
- Cloud projection (`cloud_bundle`) uses key allowlists for every block and sends no headline text. News is reduced to publisher domain, date, tags, `important` and `kind`. Red flags (first 8) carry id, code, severity, subject, evidence key, as-of date and confirmed; the message is dropped for news-derived flags. The research backup projection (`research_backup_bundle`) sends only market, news metadata and reported ratios.

### Where enforcement happens

- Engine: `Engine.evaluate_candidate` runs `gate_check` after the five reviews. Approval needs consensus and a gate `PASS`; with no gate result it is not approved. On a non-PASS gate the stored Critical Review report keeps its original verdict and gains `forced_decision: "HOLD"` and `gate`; the original decisions are also kept unchanged in `original_reviews`. Outcome code `INVESTOR_GATE`. Staleness uses today's IST date, never a replay session date.
- Research (`backend/research.py`): the gate runs after the reviews; a non-PASS gate removes the Critical Review's support from the supported count. The verdict is recorded with `research_id` only after the research window check succeeds.
- `core.commit_paper_fill` calls `require_investor_gate` before `RiskEngine().validate`, so a gate failure never reaches risk or fill logic:
  - Autonomous BUYs (managed or rotation) need the latest verdict for that exact symbol to be `PASS`, not expired (300 s), and matching the candidate id. They are also blocked when the latest verdict on any other venue of the same issuer (ISIN) is not PASS, at any age; rotation passes the ISIN to `approval()`, so this runs before the SELL leg.
  - Manual BUYs are blocked when the latest verdict for that symbol is not PASS, regardless of age, or when the latest verdict on any venue for the same issuer (ISIN) is not PASS. With no verdict at all for the symbol, manual BUYs are blocked too ("No investor analysis on record"); run the analysis first. Changed 2026-12-11 to fail closed.
  - A blocked order is audited as `investor_gate_order_blocked`.
- Rotation: `rotation.approval()` calls `require_investor_gate` for the replacement BUY before the SELL leg commits, so a failed gate cannot strand a sale.
- SELL, protective, emergency and liquidation exits, and cancellation of orders or rotations are never gated (`require_investor_gate` returns for any non-BUY or protective order).

### Audit and persistence

- Table `investor_gate_verdicts` (schema 15, backed up before upgrade): symbol, issuer, verdict, data_state, threshold_days, reporting_period_end, publication_at, source_retrieved_at, reasons, flags (each with `addressed`, `status`, `rejection_reason`), warnings, original_reviews (the five decisions verbatim), forced override, candidate_id, research_id, evaluated_at, expires_at.
- `evaluated_at` and `expires_at` are Unix seconds; the pass lifetime is `PASS_TTL_SECONDS = 300`.
- Audit entries: `investor_gate_settings_applied`, `investor_gate_passed`, `investor_gate_blocked`, `investor_gate_order_blocked`.

## Endpoints

All three call `localhost_settings` and reject non-local origins.

| Method and path | Purpose |
| --- | --- |
| `GET /api/investor-analysis/{symbol}` | Earnings, ownership, tagged news, red flags, summary, source status and the latest stored gate verdict. Response is `Cache-Control: no-store`. A held issuer returns `blocked: true` with no data. In fixture mode it returns `sources.status = "unavailable"` and makes no Upstox call. A non-company ISIN returns unavailable. |
| `GET /api/investor-gate/settings` | Returns `{"stale_after_days": 135}` (current value). |
| `PUT /api/investor-gate/settings` | Body `{"stale_after_days": N}`, N an integer 30 to 365, else HTTP 422. Audited. |

Check the setting:

```
curl http://127.0.0.1:8001/api/investor-gate/settings
```

## How to change it

- Stale threshold: the PUT endpoint above, or default in `GateSettings` in `backend/investor_gate.py`.
- News tag keywords: `TAG_KEYWORDS` and `IMPORTANT_TAGS` in `backend/investor_analysis.py`.
- Generic-assessment deny-list: `GENERIC_ASSESSMENTS` in `backend/investor_gate.py`.
- Flag-review cap: the `[:6]` slice in `CriticalReview` and `maxItems` in `_critical_schema_extra`, both in `backend/engine.py`.
- Pass lifetime: `PASS_TTL_SECONDS` in `backend/investor_gate.py`.
- Cache keys and TTLs: `FIN_KEY`, `HOLD_KEY` in `backend/investor_routes.py` (30 min and 6 h).

## Limitations

- Upstox supplies no filing publication timestamps, so `publication_at` is always null ("not supplied by source"). Age is measured from the reporting period end.
- `source_retrieved_at` in engine evidence is the time the evidence bundle was built, not when the upstream data was cached or published. The analysis endpoint instead derives it from the cache expiry minus the TTL.
- Stage 3 sources are absent: SEBI insider disclosures, NSE/BSE bulk and block deals, mutual-fund monthly portfolios.
- More than 6 flags: only the first 6 `flag_reviews` entries are kept, so the flags beyond them cannot be addressed and a confirmed critical flag among them blocks. This gives a conservative HOLD. The card lists at most 8 flags in the summary.
- The live Upstox share-holdings response shape is unverified against a live account; it has only been tested against a stub. If the real payload differs, ownership shows "unavailable" and ownership flags will not fire.
- Quarterly data must be in crore units; other units are treated as MISSING.
- Parked, pre-existing, not fixed in Stage 1: these endpoints do not call `localhost_settings`: `POST /api/emergency-stop`, `PUT /api/preferences`, `POST /api/backtests`, `/api/upstox/instruments`, and `WS /api/stream` (it checks Origin against Host but not the hostname).
