# NEXUS PRO: review package status (completed vs pending)

Source review: `new_version/NEXUS_Scanner_Decision.zip`. It contains the FINAL execution protocol, the Consolidated and Supplemental prompts, the PRO Audit (C01–C24, A–Z), the Performance Audit (D/A/T), the 31-Research report, the Scanner Decision report and the repository scorecard.

Phase 0 deliverables are in `new_version/review/phase0/`. The traceability IDs below (MR-xx) come from `NEXUS_MASTER_REQUIREMENTS.md`.

Branch `p1/integration` (worktree `wt-sl-int`). Not pushed. Last updated 2026-12-14.

Status values follow the protocol, with evidence levels in brackets:
- **DONE**: implemented and covered by tests [unit tested / mocked integration].
- **IN PROGRESS**: an agent is building it now.
- **PENDING**: approved scope not started, or awaiting approval.
- **BLOCKED**: needs an input from you.

Nothing here has real-model, authenticated-API or market-hours evidence yet. That comes when you test on the personal laptop.

## Global guarantees (unchanged throughout)
- Real Trading is locked by a code constant. No order endpoint can be reached; this is proven by `tests/test_s1_reachability.py`.
- Free Only routing is the default. No network access in tests: the guard is on in every run, and fixture mode refuses web requests.
- The personal-laptop DB is not touched. Migration is prepared only (`scripts/nexus_migrate.py`, dry run by default).
- **This build is schema 17.** The personal DB is at 16. Follow `docs/handover/MIGRATION.md` (dry run first) or test with a fresh data folder.

## Phase 0: inspection (DONE)
| Deliverable | Status |
|---|---|
| Every instruction in the 3 prompts mapped to an owner (`00-instruction-checklist.md`) | DONE |
| 12 detailed reports covering every item of every review doc; HTML and PDF copies checked as duplicates | DONE |
| `NEXUS_MASTER_REQUIREMENTS.md`: 73 deduplicated gaps, S1–S8, defects a–f, benchmarks, packages, questions | DONE |
| `OMNIQUANT_FEATURE_GAP_ANALYSIS.md` (31 features; no web access, so claims are NOT VERIFIED) | DONE |
| Independent verification of 20 critical claims (`13-verification.md`: 10 confirmed, 10 partly, 0 refuted) | DONE |

## Your decisions recorded (2026-12-14)
- **Buddy:** may use any available model through the router. Cloud models never receive your question, portfolio or live prices.
- **Emergency Stop:** a manual sell asks Sell or Hold first.
- **Navigation:** fold into the protocol's six workspaces and keep every old link (Package 7).
- **Missing inputs:** the Master Handover A–O, the 15-section Addendum and the 13-state spec were not supplied. Packages 3–4 stay blocked.

## Completed work
### Package 0: test safety (DONE)
| ID | Item | Status |
|---|---|---|
| MR-01 | Tests and the e2e server refuse any DB outside the temp folder | DONE |
| MR-02 | `.gitignore` covers logs, DBs, keys, tokens and secrets | DONE |
| MR-38 | Network guard on every pytest run. 3 real internet leaks were found and fixed at the root: Upstox `request_bytes` refuses in fixture mode | DONE |

### Package 1A: AI Buddy containment + cost caps (DONE)
| ID | Item | Status |
|---|---|---|
| MR-03 (C01) | Buddy drawer routes through the AI router with Free Only respected. No AI call during Emergency Stop. Cloud models get a sanitized payload only (no question, portfolio, prices or Upstox financials). | DONE |
| MR-04 (C11) | The request is claimed before any AI call, so there is no duplicate spend. Stale claims expire. | DONE |
| MR-05 (C23) | The daily AI cap stays exact after requeues (append-only runs table). Day keys use IST everywhere. | DONE |

### Package 1B: scanner reliability (DONE)
| ID | Item | Status |
|---|---|---|
| MR-06 (C04) | Stage 1 can no longer hang. This includes a cancel while the queue is full, a critical issue found and fixed in review. | DONE |
| MR-07 (C09) | One failed quote batch no longer discards the others. Failed keys are listed explicitly. | DONE |
| MR-08 | Quote age and PASS expiry use the clock at the moment of use. Freshness is checked per exchange. | DONE |
| MR-09 (pipeline) | Database errors show as a delay reason, not as "no data" | DONE |
| MR-10 | Stall watchdog with a progress age. A long gap backfill keeps progress alive (review fix). | DONE |
| MR-11 | Resume cursor validated by key count, hash and reference | DONE |

### Package 1D: safety invariants (DONE)
| ID | Item | Status |
|---|---|---|
| MR-27/28 (S7) | Tamper-evident audit log (schema v17): hash chain, actor, event id, append-only triggers, checkpoints stored outside the DB, verifier, central secret redaction. Review fixes: a restore supersedes stale checkpoints, an interrupted upgrade is repairable, the hash encoding is unambiguous. | DONE |
| MR-29 (S8) | Emergency Stop: a manual sell of a held position asks **Sell or Hold**. Only an explicit Sell goes through; BUY stays blocked. Includes the UI dialog. | DONE |
| MR-30 (S1) | Reachability tests: 159 routes driven, Upstox is GET-only, no order path, workers pinned, lock not overridable. OAuth scopes NOT VERIFIED. | DONE |
| MR-31 (S2) | Hard-limit matrix: 3 entry paths × 7 limits, all blocked; AI can't clear a limit | DONE |
| MR-32 (S3) | After N consecutive evidence failures: one system warning and a pause on new research and entries. Protection keeps running. Resume endpoint added. | DONE |
| MR-33 (S3) | A manual BUY reconciles the ledger before filling | DONE |
| MR-34 (S4) | Crash at every rotation and fill commit point recovers to a valid state. The unresolved-intent branch is tested. The downtime gap is recorded, with no invented fills. | DONE |
| MR-35 (S6) | An exit with a missing tick shows as "protection waiting" and never fills at an invented price. Protection works with AI down. | DONE |
| MR-36 | Rollback never overwrites existing credential (DPAPI) files | DONE |
| MR-37 | The app refuses a DB with a newer schema than the code | DONE |

### Speed work you asked for first (DONE)
| ID | Item | Result |
|---|---|---|
| MR-61 (perf pkg 8) | Resident in-memory shortlist of all 8,872 stocks, 5 horizons | **p95 0.35 s, down from 3.76 s** (synthetic, office laptop). Results identical to the old path. `GET /api/shortlist/resident` |
| MR-50 (perf pkg 6) | Five specialists work as independent role queues across stocks. Reports are sealed per stock, evidence snapshot and attempt. The five-vote rule is unchanged. | Mock AI, 5×5 at 2 s/call: serial 56 s → 1 slot 52 s → **2 slots 28 s**, identical decisions |

## In progress
| Item | Status |
|---|---|
| Two Upstox apps as read-only data routes: Analytics plus the Algo app. Order endpoints are blocked by an allowlist. Off by default until the benchmark proves it helps. Settings panel for the Algo token. Benchmark script for your laptop. | IN PROGRESS |
| Performance logs: API request timing by route, dashboard workspace load timing and AI/stage timings, written to `data/perf-logs/*.jsonl` (7 days kept). A Settings → Performance panel shows p50/p95/p99. | IN PROGRESS |
| Timing hooks in scanner, research and Upstox stages (one line each, added after the above land) | PENDING (next) |

## Pending (needs your approval per package)
### Package 1C: evidence and AI decisions
| ID | Item |
|---|---|
| MR-12 (C05) | **Long-term and multibagger ranks read the oldest year's financials.** Debt/equity is always empty. |
| MR-13 (C06) | The feature cache misses older-bar, volume and benchmark changes |
| MR-14 (defect a) | No UNAVAILABLE vote. The News prompt says REJECT when evidence is missing. |
| MR-15 (defect b) | Evidence shows "not recorded". Available/missing evidence isn't stored immutably per decision. |
| MR-16 (defect c) | No provenance guard against synthetic or undated evidence |
| MR-17 (defect d) | Decision writes have no idempotency key. The fixture path writes duplicates. |
| MR-18 (defect e) | Shortlist scores are capped at exactly 100, so candidates tie. Score compression needs your approval. |
| MR-19 (defect f) | Old or undated news counts as fresh, and empty fetches keep the VERIFIED badge |
| MR-20–MR-26 | The news policy rewrites a submitted vote. Critical Review attribution. Cache-hit gate difference. In-flight join with older evidence. Distinct-role count. Refresh before the TTL. Numbers in specialist text. |

### Package 2: financial correctness
| ID | Item |
|---|---|
| MR-39 (C02) | Rotation buys skip the net reward-to-risk floor and use fixed 98%/104% levels |
| MR-40 (C03) | Daily loss may use the wrong session's previous close. Decision needed: block, or flag only? |
| MR-41 (C13) | A manual BUY's PASS never expires (decision needed) |
| MR-42 | Fees are not versioned or dated. There is a flat 0.035% fallback and no golden contract-note tests (needs your contract notes). |
| MR-43 | Manual fills use the last traded price, not bid/ask. No price-band check. |

### Package 5: remaining data and performance
| ID | Item |
|---|---|
| MR-47 (D1) | Research waits on pacing before checking its own cache |
| MR-48 (D4) | Network work runs before Stage 1. The order is encoded in an existing test. |
| MR-49 (A3) | Freed research slots refill only on the next shortlist cycle (900 s off-market) |
| MR-51–53 | Pre-warm-up leaders · NSE/BSE pool edge cases (partly fixed in the resident path) · intraday uses prior-day volume |
| MR-54/55 | Synchronous SQL on the event loop (about 0.3 s per AI call) · admission and retry rules (Q22) |
| MR-56/57 | Market timings memo · **verified exchange holiday calendar** |
| MR-58/59 | Baseline instrumentation (being addressed by the performance logs) · blocked reasons in the status |
| MR-60 | **Dashboard p95 under 1 s:** Mission page 1.8 s and first shortlist row 1.7 s still above target. Needs the personal-laptop baseline. |
| MR-62 | Upstox Analytics vs Algo benchmark (script being built; runs on your laptop with approval) |
| MR-63 | 20 names in 900 s is infeasible at 30 s/call with five required reviews (minimum 3,000 s). The target needs restating. |
| MR-64/65 | Instrument master (company vs exchange listing) · point-in-time history and survivorship |
| MR-66 | Prediction registry (append-only, schema v18 needs approval) |
| MR-67/68 | Source-health dashboard · research in pre- and after-market |

### Package 6: product modules
| ID | Item |
|---|---|
| MR-69 | AI Buddy verdict-first answer (BUY ELIGIBLE / WATCH / HOLD / AVOID / BLOCKED / INSUFFICIENT DATA) with an independent risk verdict |
| MR-70 | Smart Money & Insider Radar (fixture-only until feeds and terms are verified) |
| OmniQuant | Ideas only, no code reuse (no licence found). Pick features from the gap analysis. |

### Package 7: navigation and release
| ID | Item |
|---|---|
| MR-71 | Fold the 12 top-level items into the protocol's six workspaces and keep every old link (decision made) |
| MR-72 | Exclude `docs/screenshots/` from the release |
| MR-73 | Update the stale docs: PROJECT_STATUS, REQUIREMENTS_AUDIT, TEST_REPORT, readme, HANDOVER:90, M2-RELEASE-NOTES:44 |

## Blocked (needs your documents)
| Item | Needs |
|---|---|
| Package 3: capital architecture (sleeves, horizons, reservations, 13-state machine) · MR-44, MR-45 | Master Handover A–O, the 15-section Addendum, the 13-state spec |
| Package 4: autonomous portfolio (opportunity comparison, allocation, reinvestment) · MR-46 | Package 3 |
| Historical root causes of defects b, c and d (7 Dec and 5 Dec rows) | A disposable copy of those DB rows |

## Small follow-ups from this round
- Audit checkpoints are now superseded on restore; they still need adding to the backup file list.
- The evidence pause has its own endpoint; it still needs adding to the engine status payload.
- Some fixture-mode routes still attempt outbound requests (blocked). Trace which ones.
- Show the downtime gap at the top level of the session status.
- On restart, an abandoned Buddy claim stays "ANALYSING" until the same question is asked again.
- `verify_audit_chain` should run at startup or in the recovery report.

## Your open questions
1. Refuse Upstox OAuth tokens as market-data tokens (Q5)?
2. Fee rates and redacted contract notes (Package 2)?
3. A missing previous close: block buys, or flag only? Should a manual BUY's PASS expire?
4. Approve a web-access step to verify licences, NSE/BSE feeds, fee source URLs and Upstox limits?
5. Score compression (changes shortlist order)? Prediction-registry schema v18? Research in pre- and after-market?
6. Supply the Master Handover, the Addendum and the 13-state spec to unblock Packages 3–4.
