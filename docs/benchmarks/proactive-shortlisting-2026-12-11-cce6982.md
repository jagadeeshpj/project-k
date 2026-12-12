# Proactive shortlisting benchmark (cce6982)

- Machine: 22 CPUs, 32188 MiB RAM, Python 3.15.1, SQLite 3.53.4, calibration loop 0.525 s
- Dataset: 5000 symbols x 260 sessions (synthetic)

## T2 Stage 1 (PASS, target 15 s cold)

| run | cold_s | warm_s |
|---|---|---|
| 1 | 6.625 | 1.463 |
| 2 | 10.001 | 1.808 |
| 3 | 7.880 | 1.769 |
| 4 | 8.056 | 1.521 |
| 5 | 7.153 | 1.290 |

Instruments per second (cold, median): 634.534

## T3 Rerank (PASS, target 60 s)

| injected latency ms | runs (s) |
|---|---|
| 100 | 1.651, 1.649, 1.649, 1.550, 1.707 |
| 400 | 4.606, 4.550, 4.520, 4.797, 4.624 |
| 1500 | 15.516, 15.521, 15.869, 16.670, 15.587 |

Quote batches: 10, pool rows committed: 200

- Synthetic universe only; fixture transport; temp DB; no network.
- Long-term and multibagger use one fixed synthetic fundamentals record.
- machine.calibration_s is a fixed pure-Python loop timed at start; compare it across runs to judge CPU contention.
- instruments_per_s = symbols / median(cold_s).
- t3 is trigger to pool committed: quote fetch through the scheduler and UpstoxMarket, then scoring and persist.
