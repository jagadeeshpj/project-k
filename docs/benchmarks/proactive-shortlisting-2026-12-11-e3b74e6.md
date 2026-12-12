# Proactive shortlisting benchmark (e3b74e6)

- Machine: 22 CPUs, 32188 MiB RAM, Python 3.15.1, SQLite 3.53.4, calibration loop 0.336 s, CPU busy at start 67.2%
- Dataset: 5000 symbols x 260 sessions (synthetic)

## T4 First AI-reviewed opportunity (PASS, target 180 s)

Mock provider latencies; 5000 symbols; cycle poll 5.0 s.

| case | first new review s | first reused s | first dispatch s | first research done s | first cycle s | result |
|---|---|---|---|---|---|---|
| 2s_local | 61.067 | 2.187 | 7.841 | 61.261 | 61.456 | PASS |
| 10s_local | 62.400 | 2.384 | 8.705 | 62.488 | 62.583 | PASS |
| 30s_local | 164.022 | 2.331 | 8.710 | 164.085 | 61.175 | PASS |
| 2s_cloud | 74.204 | 2.301 | 8.319 | 74.260 | 75.225 | PASS |
| 10s_cloud | 53.816 | 1.866 | 8.483 | 53.980 | 54.151 | PASS |
| 30s_cloud | 90.230 | 1.742 | 5.917 | 90.372 | 40.379 | PASS |

## T5 Top 20 researched (FAIL, target 900 s)

| case | time to 20 s | completed | failed | research rows | stopped | run s | result |
|---|---|---|---|---|---|---|---|
| 2s_local | 456.770 | 25 | 0 | 35 | target | 456.782 | PASS |
| 10s_local | 717.968 | 21 | 0 | 29 | target | 717.977 | PASS |
| 30s_local | n/a | 9 | 0 | 21 | timeout | 1200.089 | FAIL |
| 2s_cloud | 319.542 | 22 | 0 | 33 | target | 319.566 | PASS |
| 10s_cloud | 311.623 | 20 | 0 | 31 | target | 311.630 | PASS |
| 30s_cloud | 421.184 | 20 | 0 | 29 | target | 421.191 | PASS |

## T1 backend GET /api/shortlist (PASS, p95 target 2000 ms)

| p50 ms | p95 ms | max ms | requests | rows | cold start s (separate) |
|---|---|---|---|---|---|
| 29.288 | 95.123 | 153.154 | 100 | 200 | 2.812 |

- Synthetic universe only; fixture transport; temp DB; no network.
- machine.calibration_s is a fixed pure-Python loop timed at start; compare it across runs to judge CPU contention. machine.cpu_busy_pct is the system-wide CPU use over 0.5 s at start (the machine is shared with other agents).
- Mock provider latencies; real-provider results require a user-run benchmark.
- t4/t5: full ShortlistPipeline worker loop with production default sizes (pool 200, detail 50, ai 20, 10 research jobs per market cycle, 2 outstanding jobs) and a real ResearchService lane; only Engine.review is mocked (MockReviewer, injected latency), evidence is a fixed synthetic bundle, and the clock is pinned to a Friday 12:00 IST market window.
- mode local = one review at a time (Free Only local gate); cloud = reviews in parallel. Mock reviews bypass the AI router, so ai_daily_calls is never consumed and its cap is not exercised.
- first_new_s = start to the first Stage-5 outcome built on a review made in this run (no previous snapshot). first_reused_s = a restarted pipeline over the left-over snapshot: start to the first outcome that carries completed research, with no new review.
- t5 counts DONE Stage-4 rows; the run stops at 20 completions, when no research remains, or at timeout_s (1200.0 s). The pipeline re-runs a cycle every cycle_poll_s (5.0 s) here; the app's cadence is rescore_minutes (900 s), and the 10-per-cycle cap means 20 completions need at least two cycles, so production T5 adds cadence waits.
- ai cases ran with 3 worker process(es); parallel cases share the CPU.
- ai wall time 1795.6 s.
- t1_backend: GET /api/shortlist (200 published rows, all horizons) through the FastAPI TestClient; the target is the page-visible time, so this is only its backend slice. cold_start_s = uvicorn process start to first 200 on a minimal app hosting shortlist_router (backend.app wiring is T15), reported separately and not counted against T1.
