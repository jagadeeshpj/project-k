# Proactive shortlisting benchmark (25998d5)

- Machine: 22 CPUs, 32188 MiB RAM, Python 3.15.1, SQLite 3.53.4, calibration loop 0.164 s, CPU busy at start 14.7%
- Dataset: 5000 symbols x 260 sessions (synthetic)

## T4 First AI-reviewed opportunity (PASS, target 180 s)

Mock provider latencies; 5000 symbols; cycle poll 5.0 s.

| case | first new review s | first reused s | first dispatch s | first research done s | first cycle s | result |
|---|---|---|---|---|---|---|
| 2s_local | 18.960 | 1.743 | 1.716 | 19.119 | 9.253 | PASS |
| 30s_local | 163.733 | 3.848 | 1.768 | 163.886 | 9.225 | PASS |

## T5 Top 20 researched (FAIL, target 900 s)

| case | time to 20 s | completed | failed | research rows | stopped | run s | result |
|---|---|---|---|---|---|---|---|
| 2s_local | 142.836 | 20 | 0 | 33 | target | 142.842 | PASS |
| 30s_local | n/a | 7 | 0 | 21 | timeout | 1200.055 | FAIL |

- Synthetic universe only; fixture transport; temp DB; no network.
- machine.calibration_s is a fixed pure-Python loop timed at start; compare it across runs to judge CPU contention. machine.cpu_busy_pct is the system-wide CPU use over 0.5 s at start (the machine is shared with other agents).
- Mock provider latencies; real-provider results require a user-run benchmark.
- t4/t5: full ShortlistPipeline worker loop with production default sizes (pool 200, detail 50, ai 20, 10 research jobs per market cycle, 2 outstanding jobs) and a real ResearchService lane; only Engine.review is mocked (MockReviewer, injected latency), evidence is a fixed synthetic bundle, and the clock is pinned to a Friday 12:00 IST market window.
- mode local = one review at a time (Free Only local gate); cloud = reviews in parallel. Mock reviews bypass the AI router, so ai_daily_calls is never consumed and its cap is not exercised.
- first_new_s = start to the first Stage-5 outcome built on a review made in this run (no previous snapshot). first_reused_s = a restarted pipeline over the left-over snapshot: start to the first outcome that carries completed research, with no new review.
- t5 counts DONE Stage-4 rows; the run stops at 20 completions, when no research remains, or at timeout_s (1200.0 s). The pipeline re-runs a cycle every cycle_poll_s (5.0 s) here; the app's cadence is rescore_minutes (900 s), and the 10-per-cycle cap means 20 completions need at least two cycles, so production T5 adds cadence waits.
- ai cases ran with 2 worker process(es); parallel cases share the CPU.
- ai wall time 1326.2 s.

## M2 perf findings (measured; 5000 symbols, mock reviewer, local gate = 1 review at a time)

| case | before (e3b74e6, 3 parallel cases) | after (this run, 2 parallel cases) |
|---|---|---|
| 2s_local T5 | 456.8 s, PASS | 142.8 s, PASS (no regression) |
| 30s_local T5 | FAIL: 9/20 at 1200 s, 39 review calls | FAIL: 7/20 at 1200 s, 35 review calls |

- The 30 s case is bound by the serialized local model: 35 calls x 30 s = 1050 s of 1200 s busy (88 %). One finished symbol needs 5 specialist reviews = 150 s, so 20 distinct symbols need >= 3000 s; 900 s allows at most 6. The two runs differ in contention (before ran 3 cases in parallel, after 2), so the 9 vs 7 difference is not a regression signal.
- The before/after 2s_local gain is not attributable to the change alone: the earlier run shared the CPU with 3 cases, and the dispatcher change only matters when sibling horizons of one symbol are queued together.
- Change: rows of one symbol (all horizons) share one research job and one slot/reserve; never-researched symbols go before refreshes; larger sibling groups first. Five-specialist rule, reserves, Emergency Stop and the outstanding/daily caps are unchanged.
- Bounded local concurrency above the provider limit is not allowed, so it cannot lift T5 for a one-at-a-time local model.
