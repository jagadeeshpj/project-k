# Resident shortlist: 8,872 keys, all horizons, rank + publish

Label: synthetic fixture, office laptop; not the personal Windows baseline. Rendered from resident-shortlist-2026-12-14.json only.

| run | path | runs | p50 s | p95 s | p99 s |
|---|---|---|---|---|---|
| before (a478ea8) | current | 10 | 3.6488 | 3.7567 | 3.7567 |
| after (10a02a8) | current | 20 | 2.4621 | 2.7214 | 3.2320 |
| after (10a02a8) | resident | 20 | 0.2304 | 0.3519 | 0.3523 |

Candidate target p95 < 1.0 s: PASS (resident). Top-N parity resident vs current at 8,872 keys: yes.

## Before (a478ea8)

- Machine: 22 CPUs, 32188 MiB RAM, Python 3.15.1, SQLite 3.53.4, calibration loop 0.268 s, CPU busy at start 26.3%
- Dataset: 8872 symbols x 260 sessions (synthetic)

## Resident rank all horizons + publish (FAIL, candidate target p95 < 1.0 s)

8872 keys, warm features, 10 runs.

| path | p50 s | p95 s | p99 s | raw s |
|---|---|---|---|---|
| current | 3.6488 | 3.7567 | 3.7567 | 3.7019, 3.7567, 3.6457, 3.6677, 3.6362, 3.6272, 3.6630, 3.6519, 3.5989, 3.6190 |

current breakdown (s): features 2.9575, 3.0402, 2.9415, 2.9515, 2.9413, 2.8971, 2.9688, 2.9249, 2.8964, 2.8999; rank 0.7136, 0.6923, 0.6807, 0.6897, 0.6727, 0.7086, 0.6718, 0.6985, 0.6809, 0.6791; publish 0.0308, 0.0242, 0.0234, 0.0265, 0.0222, 0.0215, 0.0224, 0.0285, 0.0216, 0.0400

- Synthetic universe only; fixture transport; temp DB; no network.
- machine.calibration_s is a fixed pure-Python loop timed at start; compare it across runs to judge CPU contention. machine.cpu_busy_pct is the system-wide CPU use over 0.5 s at start (the machine is shared with other agents).
- resident: warm features already computed; no quotes (intraday is the pre-open estimate); one fixed synthetic fundamentals record. current = warm Stage-1 pass (hash check + load), score, streaming Pool, persist_pool. p95/p99 are nearest-rank over the raw runs (with few runs they equal the max).
- Label: synthetic fixture, office laptop; not the personal Windows baseline.

## After (10a02a8)

- Machine: 22 CPUs, 32188 MiB RAM, Python 3.15.1, SQLite 3.53.4, calibration loop 0.286 s, CPU busy at start 9.5%
- Dataset: 8872 symbols x 260 sessions (synthetic)

## Resident rank all horizons + publish (PASS, candidate target p95 < 1.0 s)

8872 keys, warm features, 20 runs.

| path | p50 s | p95 s | p99 s | raw s |
|---|---|---|---|---|
| current | 2.4621 | 2.7214 | 3.2320 | 2.4368, 2.4979, 2.3031, 2.3891, 2.4139, 2.6557, 2.4874, 2.5082, 2.4186, 2.3374, 2.3567, 2.3113, 2.3447, 2.3710, 2.5418, 2.5261, 2.6537, 2.6231, 2.7214, 3.2320 |
| resident | 0.2304 | 0.3519 | 0.3523 | 0.2346, 0.2351, 0.3519, 0.2301, 0.2362, 0.2214, 0.3285, 0.2306, 0.2208, 0.2609, 0.2311, 0.3523, 0.1652, 0.1492, 0.1412, 0.1396, 0.2437, 0.1592, 0.1679, 0.1937 |

current breakdown (s): features 1.8113, 1.9055, 1.7521, 1.8263, 1.8362, 2.0360, 1.9084, 1.8280, 1.8451, 1.7591, 1.8108, 1.7434, 1.7713, 1.8243, 1.9750, 1.8826, 2.0221, 1.9472, 1.9720, 2.4020; rank 0.5811, 0.5655, 0.5294, 0.5413, 0.5503, 0.5847, 0.5630, 0.6321, 0.5407, 0.5463, 0.5230, 0.5377, 0.5225, 0.5265, 0.5480, 0.6160, 0.5929, 0.6592, 0.7090, 0.7899; publish 0.0444, 0.0269, 0.0216, 0.0214, 0.0274, 0.0350, 0.0159, 0.0481, 0.0327, 0.0320, 0.0229, 0.0302, 0.0508, 0.0202, 0.0188, 0.0274, 0.0388, 0.0167, 0.0404, 0.0401

resident breakdown (s): rank_publish 0.2346, 0.2351, 0.3519, 0.2301, 0.2362, 0.2214, 0.3285, 0.2306, 0.2208, 0.2609, 0.2311, 0.3523, 0.1652, 0.1492, 0.1412, 0.1396, 0.2437, 0.1592, 0.1679, 0.1937

Resident vectors loaded once at startup in 0.2235 s (not timed per run). Top-N parity with the current path (same keys, scores and order per horizon): yes.

- Synthetic universe only; fixture transport; temp DB; no network.
- machine.calibration_s is a fixed pure-Python loop timed at start; compare it across runs to judge CPU contention. machine.cpu_busy_pct is the system-wide CPU use over 0.5 s at start (the machine is shared with other agents).
- resident: warm features already computed; no quotes (intraday is the pre-open estimate); one fixed synthetic fundamentals record. current = warm Stage-1 pass (hash check + load), score, streaming Pool, persist_pool. p95/p99 are nearest-rank over the raw runs (with few runs they equal the max).
- Label: synthetic fixture, office laptop; not the personal Windows baseline.
