# Proactive shortlisting benchmark (cce6982)

- Machine: 22 CPUs, 32188 MiB RAM, Python 3.15.1, SQLite 3.53.4, calibration loop 0.432 s
- Dataset: 5000 symbols x 260 sessions (synthetic)

## T2 Stage 1 (FAIL, target 15 s cold)

| run | cold_s | warm_s |
|---|---|---|
| 1 | 75.474 | 17.889 |
| 2 | 68.018 | 15.282 |
| 3 | 84.424 | 22.987 |

Instruments per second (cold, median): 66.248

- Synthetic universe only; fixture transport; temp DB; no network.
- Long-term and multibagger use one fixed synthetic fundamentals record.
- machine.calibration_s is a fixed pure-Python loop timed at start; compare it across runs to judge CPU contention.
- instruments_per_s = symbols / median(cold_s).
- t3 is trigger to pool committed: quote fetch through the scheduler and UpstoxMarket, then scoring and persist.
