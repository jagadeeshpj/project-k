# NEXUS PRO final handover (2026-12-11)

Branch `shortlist/integration` (worktree `wt-sl-int`). Not pushed. Paper trading only, live execution disabled.
**Not done and still needs your separate approval:** deploying to port 8001, and migrating the real `data/nexus.db`.

## What is in this build
- **UI/UX redesign:** 8 workspaces plus the classic views.
- **News intelligence:**
  - Indian RSS and official sources, https only.
  - Two-tier risk: CONFIRMED_CRITICAL and SERIOUS_UNVERIFIED.
  - Deterministic resolution.
- **Proactive shortlisting:**
  - Stages 1–5, Main Brain and the research dispatcher, with budget, reserves and Emergency Stop.
  - On by default at first boot.
  - Startup recovery puts existing positions first.
- **Strategy book:** intraday, swing, short-term, long-term and multibagger.
  - Each strategy has its own authorization, capital, holding period, score and reward-risk floors, stop and target, and risk limits.
  - **Every strategy is OFF by default.**

## Your decisions, as implemented
| Decision | Status |
|---|---|
| Auto paper entries per strategy, each with its own authorization and limits; 5 approvals, investor gates and independent checks kept | Done (`backend/strategy_book.py`, `GET/PUT /api/strategies`). The existing momentum engine counts as **intraday**, so no autonomous entry happens until you authorize a strategy. |
| Proactive shortlisting on at first boot; recovery; positions first; budgets respected; research never authorizes trading | Done. Verified: 99 research jobs created 0 orders. |
| Critical flags: headlines never clear CONFIRMED_CRITICAL | Done. "SEBI drops fraud charges" does not clear it. Clearing requires fresh, authenticated, official, favourable evidence that names the topic and is not a lost appeal. |
| Demo dataset removed after tests, identity verified | See the "Demo dataset" section. |

## Test results (final build)
- **pytest: 895 passed, 0 failed** (`final4-pytest.log`).
- **Playwright: all 27 specs pass** (26 harness specs including `handover-provenance`, plus legacy `terminal.e2e`).
  - The full run had 24 pass and 3 fail: news-settings, shortlist-workflow and handover-provenance.
  - All three were timing races under CPU load, not product bugs. I fixed the specs and each passed on rerun.
- **Fixed during final validation:**
  - news-settings: the strategy section reused `news-*` CSS classes.
  - redesign-quality: the Tab tour started mid-page.
  - terminal.e2e: it needed Emergency Stop released for its research step. Note that its default target URL is `:8001`, so it must be run with `NEXUS_SCREENSHOT_URL` pointing at an isolated server. Before I caught this, one run did a read-only page load of :8001; nothing was written.
  - handover-provenance: a read-only SQLite handle hit a WAL truncate error.
  - Earlier fixes: the demo-dataset race, axe link underline, the Emergency Stop research gap, a missing catalog `segment`, and the demo showing a BUY with 4/5 approvals.

## Workflow verification (`workflow-verification.md`)
All of these PASS:
- **Buddy:** no raw headlines are sent to cloud AI.
- **Shortlisting:** existing positions come first.
- **News CRITICAL handling:** works as described in the decisions table.
- **Persistent tracking:** survives a restart.
- **Startup recovery:** works.
- **Protective exits:** fill even while Emergency Stop is on.
- **Provenance:** 12 of 12 UI items traced to DB rows.
- **Emergency Stop:**
  - stops new entries and AI dispatch;
  - manual research now returns 409;
  - the research worker holds all dispatch, including sessions started from Buddy.

## Visual verification (`ui-verification.md`, `screenshots/`, 78 PNGs)
I checked 77 routes in Edge with DevTools (console, network, performance). There were no high-severity issues, and the UI matched the API for decisions, shortlist, holds and news. Open issues:
- **Medium:** Radar always requests `/api/investment/ipos`. The fixture returns 404, which logs a console error; the UI correctly shows "unavailable".
- **Medium/low:** discovery counters disagree across panels. Mission shows Eligible 5,020 against Universe 5,000 (fixture data mix), and Screened 0 vs 20.
- **Low:**
  - Financials return 422 for the demo symbol, which has no ISIN.
  - Mission shows a duplicate "Mission Control" heading.
  - The `radar/funnel`, `radar/governance` and `radar/long-term` subroutes show Ranked.
  - The Buddy drawer stays open when you navigate by link.
  - With AI disabled, the event feed repeats "Research worker encountered an error".

## Benchmarks (measured; synthetic 5000×260 universe on a loaded laptop)
| Target | Result |
|---|---|
| T1 UI first row | p50 707 ms, p95 1.7 s. PASS |
| T1 backend GET | p50 29 ms, p95 95 ms |
| T2 Stage 1 cold, ≤15 s | 6.6–11.5 s. PASS. Warm: 1.3–1.8 s |
| T3 rerank, ≤60 s | 1.7–16.7 s, across AI latency of 100–1500 ms. PASS |
| T4, ≤180 s | 54–164 s. PASS in 6 of 6 cases |
| T5, ≤900 s | 312–718 s in 5 of 6 cases. **FAIL for a 30 s/call local model** (9 of 20 done at 1200 s) |
| Mission LCP / Radar LCP | 1.8–1.9 s / 0.66 s; CLS ≤0.024 |
| uvicorn cold start | 2.8 s |

The benchmark cycles every 5 s; the app cycles every 900 s, so real T5 wall time will be longer. NumPy was not needed and was not added.

## Feature preservation (`feature-matrix.md`)
157 features: 87 preserved, 14 changed, 49 new, **0 missing**, 7 untested. All 114 base routes and all 600 `index.html` ids are present. The untested features:
- `/api/paper-costs`
- `POST /api/intelligence/refresh`
- `/api/system`
- discovery `/policy` and `/focus`
- `/api/engine` GET/PUT
- AI router test/reset
- workstation decision and fill drawers

## Known limitations and unfinished items
- Rotation buys are not counted against strategy capital.
- The five-approval rule for autonomous entries is verified in code and unit tests only. The autonomous engine doesn't run on the fixture server.
- T5 fails for slow local models (see Benchmarks).
- A demo-seeded DB can't be restarted with `NEXUS_DEMO_SEED=1`. This is a test-only limitation.
- The UI issues listed under Visual verification are reported, not fixed: you asked for no new scope.
- No live data, provider or real-money flow was exercised. Everything ran on fixtures, mocks and temp DBs.

## Demo dataset
- The demo data existed only in temp DBs under `%TEMP%\nexus-*`, created by e2e runs.
- Identity check: the DB is in the temp dir, is not `nexus.db`, and carries the `demo_seed_manifest` settings row.
- Only matching DB files and their WAL/SHM files were deleted.
- Untouched: the real DB, fixtures, backups, research history, settings and audit logs.
- **Result:** 89 demo DBs deleted (with their WAL/SHM files) and 61 directories that were left empty removed. 0 demo DBs remain. 71 non-demo temp DBs were kept.
