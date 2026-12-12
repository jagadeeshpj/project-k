# Proactive shortlisting benchmark (1587859)

- Machine: 22 CPUs, 32188 MiB RAM, Python 3.15.1, SQLite 3.53.4, calibration loop 0.277 s, CPU busy at start None%
- Dataset: 5000 symbols x 260 sessions (synthetic)

## T2 Stage 1 (PASS, target 15 s cold)

| run | cold_s | warm_s |
|---|---|---|
| 1 | 11.497 | 2.138 |
| 2 | 10.692 | 1.933 |
| 3 | 11.169 | 2.042 |
| 4 | 10.616 | 2.136 |
| 5 | 11.236 | 1.968 |

Instruments per second (cold, median): 447.659

## T3 Rerank (PASS, target 60 s)

| injected latency ms | runs (s) |
|---|---|
| 100 | 2.293, 1.832, 1.741, 1.735, 1.915 |
| 400 | 4.647, 4.871, 4.910, 4.878, 4.640 |
| 1500 | 15.623, 15.666, 15.686, 15.728, 15.600 |

Quote batches: 10, pool rows committed: 200

## T1 first shortlist row (PASS, target p95 <= 2000 ms)

p50 496 ms, p95 649 ms over 10 navigations: 649, 588, 582, 510, 452, 521, 470, 496, 493, 447

- Synthetic universe only; fixture transport; temp DB; no network.
- Long-term and multibagger use one fixed synthetic fundamentals record.
- machine.calibration_s is a fixed pure-Python loop timed at start; compare it across runs to judge CPU contention.
- instruments_per_s = symbols / median(cold_s).
- t3 is trigger to pool committed: quote fetch through the scheduler and UpstoxMarket, then scoring and persist.
