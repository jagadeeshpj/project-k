# NEXUS PRO — External Review Brief (`2026-12-28`)

- **Generated (UTC):** `2026-12-29T03:14:32.231806+00:00`
- **Release branch:** `release/rc1` @ `20181f054b98383e2fe7e707e6d0cc7ef0754b0d` (`main` untouched @ `753b12a`)
- **Repository visibility:** **PUBLIC** (`HTTP 200` anonymous). Per safety rules, logs/DB exports/order dumps are **NOT** pushed to GitHub; the full sanitized archive lives locally in `C:\Users\PJ\nexus-audit\review-2026-12-28.zip`.

## Branch & Commit Lineage (`release/rc1`)
```
5981881  RC1 economics & budget tests (baseline live before push)
058bfb9  docs(memory): sanitized A-to-Z Project-K chat memory archive
3bbf002  chore(logs): sanitized 2026-12-28 runtime, perf, audit & DB logs
53054e9  fix(ui,engine): avoid false CAP_REACHED on monitor/disabled pacing; show paid INR cap
747e294  fix(batch1): close stranded flow, recovery, WAL, logging, recorder churn, router & latency
2d7edc5  docs(tooling): workspace agent skills & scanner benchmark artifacts
1495eab  test(router,news): Dec 22 AI router reliability & news projection tests (24/24)
896b2f0  fix(checkpoint-a): router chart tests, uvicorn.error dedup, SessionPacer.record, live flags
dbf3355  feat(checkpoint-b): ML snapshots, outcome labelers, ai_usage fix, shortlist hygiene, fast boot
20181f0  fix(boot): run recorder manifest SHA-256 verification asynchronously on startup
```

## Key Directories
- `backend/`: FastAPI app, engine, AI router/providers, lifecycle, recorder, shortlist, outcome labeler, PIT snapshots
- `tests/`: pytest suites (226 passed at Checkpoint B gate; 24 passed on boot-fix gate)
- `scripts/`: `backfill_trading_day_bars.py`, `benchmark_scanner.py`, `label_outcomes.py`, `archive_synthetic_decisions.py`
- `docs/project-memory/`: sanitized A-to-Z memory archive (`82` transcripts backed up outside Git)
- `docs/review-2026-12-28/`: this brief + `wip-ws-ui.diff` + `test_ai_router_chart` before/after evidence

## Safety Invariants
- `REAL_ORDERS_PERMITTED = False`, `live_execution_enabled = false`, strict `PAPER` mode
- Upstox strictly read-only; paid Gemini Slot #1 and Rs 950/month cap untouched
- Zero merges to `main`; zero force-pushes; live `data/nexus.db` backed up before every write (`nexus-pre-batch1-20261228.db`, `nexus-pre-checkpoints-20261228.db`)

## `2026-12-28` Closed-Trade Reconciliation (Re-Verified Read-Only)
- Open positions: `0` | Cash: `Rs 9988.02` | `unresolved: 0`
- `trading_days[2026-12-28]`: `opening_cash_paise=1000000`, `realized_paise=-1198`
- Orders (4 total):
  - `ORIENTHOT`: BUY #1 (`4 @ 180.18`, fee `89p`), SELL #3 (`4 @ 179.04`, fee `105p`), realized net `-650p` (`-Rs 6.50`, `-0.38R` closed)
  - `QPOWER`: BUY #2 (`1 @ 1750.75`, fee `217p`), SELL #4 (`1 @ 1750.00`, fee `256p`), realized net `-548p` (`-Rs 5.48`, `-0.13R` closed)

## Status of Checkpoint A & B Items
### Checkpoint A (`896b2f0`)
- `tests/test_ai_router_chart.py`: **DONE** (`14/14` passing).
  - **(a) `test_restricted_evidence_never_uses_cloud[False-True-True]`**: Proven NOT a privacy leak. Commit `f34c68ca` intentionally updated `backend/engine.py:176-181` (`local_evidence_required()`) so session reviews with *both* `allow_cloud_market_evidence=True` and `allow_cloud_research_review=True` may send strictly allow-listed projections (`backend/external_evidence.py:86-159`, `backend/ai_router.py:415,436`), never raw payloads. Added `test_session_review_with_both_cloud_flags_sends_only_projected_payload` asserting zero raw leaks; all 4 restricted combinations still block cloud.
  - **(b) `test_all_five_independent_specialists_use_authorized_cloud_when_ollama_is_down`**: Stale `groq/fallback` `context_tokens=1800` fixture after prompt growth (`95363df`, `fa29c44`) raised projected sizes to `1939-2479` tokens. Bumped fixture to `3000` (fits projected, still rejects raw `5463-5998`).
- 5 WIP UI files: **DONE** — verified unmounted/unreachable, archived in `wip-ws-ui.diff`, discarded via `git checkout --`.
- Duplicate `uvicorn.error` lines: **DONE** (`logging.getLogger("uvicorn.error").propagate = False` in `backend/logging_setup.py`; live smoke verified `1` line per boot).
- `ruff check --select F`: **DONE** — installed in `.venv` only (not in `requirements.txt`); `0` `F821`/broken imports across `backend/` & modified tests (`29× F401`, `2× F841` baseline left alone unless touched).
- `SessionPacer.record(...)`: **DONE** — wired in `backend/engine.py` (paper mode only when `budget_pacing_enabled=True`); restart hydration test passed; enabled live in `autonomous_engine`.
- `rate_limit_buckets_enabled=true`: **DONE** — persisted live in `settings.key='autonomous_engine'` (verified via `GET /api/engine`).

### Checkpoint B (`dbf3355` + boot fix `20181f0`)
- Item 8 (no silent loss): **DONE** — full `broad_decline_floor_measured` drops appended to `data/ml-logs/dropped-candidates-YYYYMMDD.jsonl`; content-addressed gzipped evidence blobs written to `data/evidence/<xx>/<sha256>.json.gz`.
- Item 9 (append-only PIT snapshots): **DONE** — `backend/pit_snapshots.py` + `pit_snapshots` table wired into `engine.py`, `shortlist_store.py`, `shortlist_pipeline.py` (zero tick-path DB writes).
- Item 10 (OHLCV bars & outcome labelers):
  - Auto bar persistence + `backend/outcome_labeler.py` (`record_trade_close_outcome`, `label_eod_outcomes`, `update_order_flow_alert_outcomes`) + `scripts/backfill_trading_day_bars.py`: **DONE**.
  - `2026-12-28` live Upstox backfill: **DEFERRED** — `token_status: "EXPIRED"` (`0` bars fabricated; re-run `PYTHONPATH=. .\.venv\Scripts\python.exe scripts/backfill_trading_day_bars.py --date 2026-12-28 --db data/nexus.db --limit 200 --intervals 5m,1d` after OAuth refresh).
- Item 11 (AI accounting & shortlist hygiene): **DONE** — fixed `ai_usage` ~61% token inflation (`release_usage()` zeroes reserved tokens on failed/invalid/cancelled calls in `ai_providers.py`); added nullable `decision_id`/`agent`/`in_tokens`/`out_tokens` to `paid_ai_usage_inr` and `decision_id` to `orders`; filtered `None` from `gate_verdict_ids` in `shortlist_pipeline._consolidate()`; normalized `BSE:` prefixes; transitioned terminal `shortlist_triggers` (`DONE`/`SUPPRESSED`); propagated `publication_at`/`effective_at`.
- Item 12 (Startup speed & `.tmp` cleanup): **DONE** — `MarketRecorder.start()` now runs SHA-256 verification asynchronously (`20181f0`); conditional `PRAGMA quick_check` skip + `PRAGMA optimize` on drain/shutdown; deleted 2 orphaned `.tmp` files (`715,100,160` B / `681.97` MB freed, `5` completed `.db` backups retained).
  - Live boot times: Boot #1 (`quick_check RUN ok`) **`9.1s`** → Boot #2 (`quick_check SKIPPED`, `wal_checkpoint_clean=True`, age `18s`) **`6.45s`** → Boot #3 (`autonomous_engine` flag verification) **`8.13s`**.

## Remaining Open Items
1. Refresh daily Upstox OAuth token before 09:15 IST and re-run `backfill_trading_day_bars.py` for `2026-12-28`.
2. `backend/shortlist_brain.py:82` still builds `[v.get("id") for v in gates.verdicts]` directly (filtered downstream in `shortlist_pipeline._consolidate()`).
3. Baseline `ruff F` has 29 unused imports (`F401`) and 2 unused locals (`F841`) outside touched scope.
4. Optional: keep dev tools like `ruff` in a separate `requirements-dev.txt` (not added to `requirements.txt`).
5. Run one full live 09:15–15:30 IST PAPER session cleanly before considering a PR/merge to `main`.

## Intentionally Excluded From Git
- `data/nexus.db*`, `data/backups/`, `data/market/v1/`, `data/app-logs/`, `data/ml-logs/`, `data/evidence/`, `.env` / secrets
- The 33 excluded local entries (`30` modified PNGs under `docs/redesign/screenshots/`, `probe-camera.ps1`, `probe-camera2.ps1`, `camera-assessment/`)
