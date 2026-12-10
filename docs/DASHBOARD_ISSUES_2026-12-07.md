# NEXUS dashboard issue review · 7 December 2026

The supplied report contained 48 defects, operational observations and acceptance questions. At the original live inspection, the daily discovery scanner had attempted **8,872 of 8,872 listings**. The trading scan showed **4,659 listings with recorded quotes**, **1,167 fresh latest observations** on the independent discovery view, and **300 equity streaming subscriptions**. These are different measurements and snapshots. The deployed session had consumed its ten daily shortlist slots. Of those ten candidates, nine lacked the required news evidence, and KAPSTON recorded four validated model responses and a Critical Review timeout. Cached TATAPOWER failures dated from an earlier configuration.

| # | Resolution | Evidence or remaining condition |
| --- | --- | --- |
| 1 | Fixed evidence handling | Reviews now run per available evidence, use closed candles, and report missing sources individually. News can include dated, verified public filings when permitted. |
| 2 | Fixed suppressed reviews | Missing news no longer prevents four other eligible specialists from assessing the evidence. A partial review cannot authorize an entry. |
| 3 | Mitigated timeout | Shorter structured responses and queue-versus-inference timeout messages. The historical KAPSTON timeout remains part of the audit history. No guarantee of a response before a future provider deadline. |
| 4 | Fixed outcome reporting | Separate missing evidence, provider failures, specialist objections and validated votes. |
| 5 | Verified | A new isolated TATAPOWER run completed five real specialist reviews using the configured Upstox connection and recorded zero orders. |
| 6 | Fixed status interpretation | The readiness badge reports configured routes. Requests and candidate documents retain their own evidence, quota and timeout outcomes. |
| 7 | Fixed classification | Stamped older quotes remain available for inspection. They retain their true timestamps and stay barred from execution. Missing quotes are shown separately. |
| 8 | Verified | The real isolated TATAPOWER run used both LM Studio and Groq under the approved independent-research fallback. |
| 9 | Explained and surfaced | Ten slots were the configured daily cap. The scheduler reports demand, reserved allowance, cooldown and admission state. |
| 10 | Coverage corrected | Attempt coverage and receipt/freshness coverage have separate fields. Scan selection avoids sorting the full universe on each pass, and production now uses verified 500-listing REST batches. Provider response latency and infrequent trades remain external factors. |
| 11 | Pipeline separated | A prior 15-second trace included time awaiting the shortlist pass. The scheduled intake is independent of the active AI review. Preserve the measured timestamps. |
| 12 | Mitigated | Shorter local responses, smaller live output budget and queue diagnostics. One loaded local model still uses its configured concurrency limit. |
| 13 | Verified scheduling | Eligible specialists are submitted together. Provider slots and local model capacity constrain actual concurrent execution. |
| 14 | Scheduling fixed | A slow accepted candidate no longer blocks the next intake pass. Daily and session limits still bound throughput. |
| 15 | Limit preserved | The configured WebSocket equity allocation is 300. Full-market discovery continues through paced REST independently of that allocation. |
| 16 | Already protected, relabelled | The feed discards duplicate observations. The counter measures discarded observations. |
| 17 | Already protected, relabelled | Older out-of-order trade timestamps are discarded. |
| 18 | Fixed visibility | Provider evidence, historical candle reuse, and validated specialist result reuse have separate counters. Live SQLite already recorded 175 evidence cache hits. |
| 19 | Fixed default visibility | Important current activity has its own unread count. Prior events remain accessible in the archive and All severity view. |
| 20 | Fixed | Discovery and trading views distinguish attempted listings, available marks, and freshness, and identify the scan scope. |
| 21 | Fixed | The autonomous engine displays the latest committed market-data scan separately from the shortlist pass. |
| 22 | Fixed | Trading-session agent state excludes independent research tasks, which appear in their own activity section. |
| 23 | Fixed | System Health uses engine scan status in production. The fixture worker remains separately labelled. |
| 24 | Fixed | The active and last validated provider and model are available in Live AI Activity and decision data. |
| 25 | Fixed | Rejection records identify unavailable inputs, the affected specialists, or an independent risk reason. |
| 26 | Fixed | Progress events are throttled and remain accessible. Important activity is the default. |
| 27 | Fixed | The status distinguishes queue deadlines, provider timeouts and incomplete output, with redacted diagnostics. |
| 28 | Fixed for new dispatches | Schema 14 tracks session provider dispatches. The dashboard distinguishes allowance consumed, recorded dispatches, provider responses and validated votes. Earlier failed attempts have no retrospective dispatch timestamp. |
| 29 | Fixed | Fixture automation, market discovery, shortlist admission and independent research have distinct labels. |
| 30 | Policy retained | Five valid approvals and independent risk checks are still required for autonomous entries. The production snapshot did not establish strategy utility or justify weakening an entry rule. |
| 31 | Fixed clipping | The upper score range compresses smoothly instead of clipping distinct candidates to 100. This change does not establish a profitable signal. |
| 32 | Improved | Live and independent research share persisted published statements and normalized ratios with a 30-minute cache. |
| 33 | Improved | A single bounded batch primes news for likely next candidates. Official article timestamps and compliance controls apply. |
| 34 | Preserved separation | Short live analyst requests use current completed bars and compact company evidence. Long-term research can load deeper financial evidence separately. |
| 35 | Improved | Intake accounts for quote freshness, turnover, spread, score, cooldown, queue and authorized allowance. |
| 36 | Guard exercised | Independent pricing, spread, freshness and opportunity expiry still gate paper entries after AI. |
| 37 | Deterministic metrics retained | Returns, relative volume, volatility, rank and position controls are calculated in code. The independent Quantitative vote remains required. |
| 38 | Verified bounded execution | Scheduler regression covers a slow review. Local and cloud specialists keep separate capacity and deadline checks. |
| 39 | Isolated lifecycle tested | Existing tests cover paper buys and sells, protection during pause and emergency stop, and risk gates. No production positions were opened to test the changes. |
| 40 | Historical and isolated validation | Existing cost, spread and slippage regression tests ran. A separate official 251-bar Tata Power walk-forward rejected the challenger. This sample did not establish profitability. |
| 41 | Operator metadata needed | The saved token has no recorded expiry. NEXUS displays that the date was not supplied. The one-year term is insufficient to infer a date without issuance metadata. |
| 42 | Fixed | A successful real connection check can be saved across restarts and is cleared when the credential is replaced. |
| 43 | Verified in separate scopes | Real fallback produced valid results in isolated independent research. Rate-limit and recovery behaviour was exercised with deterministic tests. |
| 44 | Verified in tests | Free Only, approved providers and zero-spend research authorization remained in effect. Paid models were excluded from the narrow backup. |
| 45 | Isolated recovery verified | Tests cover restarting a preserved ledger, backup verification and checkpoint recovery. Expired trading permission is not resumed. |
| 46 | Isolated protection verified | Tests cover open paper positions under pause, disconnect and reconnection. Production did not contain a position during this review. |
| 47 | Isolated protection verified | Emergency stop, shutdown guards and verified backup recovery exercised without touching the production ledger. |
| 48 | Coverage reported honestly | A full historical candle cache requires actual per-instrument history within Upstox quotas. The observed cache covers a subset; coverage is not filled with synthetic bars. |

The authenticated production scan and the independent TATAPOWER research run provide separate evidence. Unit tests and isolated Edge paper fills verify behaviour under controlled inputs. They do not establish real market-hours execution performance or a trading edge.

KAPSTON was also repeated in an isolated monitor-only session using an authenticated quote. All five local reviews completed, Critical Review finished in 20.73 seconds, and Main Brain recorded HOLD with zero orders. The 250- and 500-listing authenticated REST samples returned in 137 and 144 milliseconds respectively. Full verification details are in [TEST_REPORT.md](../TEST_REPORT.md).

Provider requirements were checked against the [Upstox news reference](https://upstox.com/developer/api-documentation/get-news/), [full quote limits](https://upstox.com/developer/api-documentation/get-full-market-quote-v3/) and [Analytics Token documentation](https://upstox.com/developer/api-documentation/analytics-token/).
