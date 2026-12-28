# Project-K (NEXUS PRO) — Chat Memory Archive Index

> **Archive Scope:** Complete A–Z project memory distilled from **82 historical & main Antigravity conversations** spanning **`2026-12-07` to `2026-12-28` (IST)**.

## Safety & Sanitization Notice

- **Strictly sanitized & Git-safe:** All 4 files in `docs/project-memory/` contain **zero raw secrets, API keys, OAuth tokens, JWTs, cookies, passwords, or `.env` values**. Any sensitive references are redacted as `[REDACTED]`.
- **File size bound:** Every file in `docs/project-memory/` is well below `1 MB` and safe to commit to Git.
- **Raw transcripts stay OUTSIDE Git:** Full raw `transcript.jsonl` copies are stored locally outside the repository and must **never** be committed or pushed to GitHub.
- **No trading/live-mode mutation:** This archive is read-only historical documentation. All NEXUS PRO hard safety invariants remain unchanged (`PAPER` mode, `REAL_ORDERS_PERMITTED=False`, `live_execution_enabled=false`, Upstox GET-only).

## Raw Backup Location (Outside Git)

| Property | Value |
| --- | --- |
| Directory | `C:\Users\PJ\nexus-backups\project-k-chat-memory-20261228\` |
| Transcript count | `82` (`<conversation_id>\transcript.jsonl`) |
| Total transcript size | `25,543,982` bytes (`24.361 MB`) |
| Extra snapshots | `git_log_snapshot.txt` (`git log --all --oneline -n 200`), `git_branches.txt` (`git branch -vv`) |
| Integrity manifest | `BACKUP_MANIFEST.json` (per-file byte size and SHA-256 checksum) |
| Note on concurrent swarm | 15 active swarm worker transcripts created during the final 3-task run (`2026-12-28 14:49+ IST`, including the memory-slice extractors themselves) are intentionally excluded from the 82 historical conversation backup. |

## Sanitized Files Under `docs/project-memory/`

| File | Purpose |
| --- | --- |
| [INDEX.md](file:///c:/Users/PJ/Downloads/Project-k/docs/project-memory/INDEX.md) | Archive overview, raw backup pointer, slice coverage, branch lineage, and safety rules. |
| [TIMELINE_A_TO_Z.md](file:///c:/Users/PJ/Downloads/Project-k/docs/project-memory/TIMELINE_A_TO_Z.md) | Chronological A–Z development narrative from `2026-12-07` through `2026-12-28`, including commit SHAs, major releases, and multi-agent audit/QA waves. |
| [DECISIONS_AND_CONFIG_MEMORY.md](file:///c:/Users/PJ/Downloads/Project-k/docs/project-memory/DECISIONS_AND_CONFIG_MEMORY.md) | Distilled owner decisions, hard safety invariants, approved strategy/budget configs, paid Gemini Slot #1 policy, Architecture v3.2 / M1a / M1b decisions, and known open P0/P1 findings. |
| [CONVERSATIONS_CATALOG.json](file:///c:/Users/PJ/Downloads/Project-k/docs/project-memory/CONVERSATIONS_CATALOG.json) | Machine-readable JSON catalog of all 82 Project-K conversations (`id`, `slice`, `date_ist`, `size_kb`, `role_or_topic`, `outcome_summary`, `key_commits_or_files`). |

## Slice Coverage (82 Total Conversations)

| Slice | Board Seq | Count | Date Range (IST) | Primary Focus |
| --- | --- | ---: | --- | --- |
| `slice-1` | `#186` | 12 | `2026-12-07` – `2026-12-27` | Stage 1/2 P0 fixes, `wt-sl-int` merge, NSE/BSE/BOTH switch, IA/browser checks, 17-part trading logic audit subagents |
| `slice-2` | `#189` | 12 | `2026-12-27 14:46–14:54` | Audit-fix subagents (Tasks D3, A4, C3, D1, C2, B5, D4, D7, A3+A5, D6, D8+A6, B4+A6) |
| `slice-3` | `#194` | 12 | `2026-12-27 14:52–23:48` | Remaining audit-fix subagents (D2, A7+A6, E1, C1, D5+B3) + E2E QA Wave 1 & standby fixers |
| `slice-4` | `#181` | 12 | `2026-12-27 22:55–23:59` | E2E QA Wave 1 (`e2e-2,3,7,8,10..15`), `@fix-discover-flow`, `@verify-e2e` |
| `slice-5` | `#195` | 11 | `2026-12-27 22:55` – `2026-12-28 00:15` | E2E fixers/verifiers/monitor + live-data audit Wave (`audit-shortlist-ai`, `audit-news-data`, `ux-home/discover/portfolio-settings`) |
| `slice-6` | `#182` | 11 | `2026-12-28 00:08–09:21` | Live-data audit fixers/verifiers (`958e143..f7bf52a`) + morning live session audit (`8d37a8b6`) |
| `slice-7` | `#184` | 11 | `2026-12-28 09:53–11:47` | Live reliability waves A/B (`fd99cf10`, `12007404`, 4-file fix + verify) + Wave C full-stack wiring & trader audit |
| `slice-8` | `#185` | 1 | `2026-12-21 13:01` – `2026-12-28 14:49` | Main development/orchestration session `923c84d7-ab29-45e9-af4b-547e70c5e6c8` (154 user turns, 7,225 lines) |

## Branch & Release Lineage

```text
main (753b12a, v2.2.0-five-workspaces, PR #1 merged from redesign/five-workspaces @ ef1639f)
 └── perf/baseline (ddc5125 -> 6c7042a -> 73bc0ae)
      ├── fix/audit-findings (27b3f84..af2abcf, merged into perf/baseline as 73bc0ae)
      └── feat/m1-schema-recorder (3345d09..a539ff1..cf596bf..f7bf52a..9019c1b..379fdc4..95363df)
           ├── feat/quant-rvol-gate-audit (3e496a6)
           └── feat/continuous-parallel-graceful-restart (943e387)
                └── release/rc1 @ 5981881  [LIVE on :8001 as of 2026-12-28 14:49 IST]
```

| Branch / Tag | Commit | Status / Note |
| --- | --- | --- |
| `main` | `753b12a` | `v2.2.0-five-workspaces` (PR #1 merged; `redesign/five-workspaces` @ `ef1639f`) |
| `pre-redesign` (tag) | `a80ae94` | Pre-redesign anchor (also `NSE/BSE/BOTH` queued_batch exchange priority) |
| `upload/latest-20261212` | `8d25b6d` | Dec 11 NEXUS PRO snapshot |
| `perf/baseline` | `73bc0ae` | Pushed; includes Fast Path v2, Hybrid v3, Split-Key router, and `fix/audit-findings` merge |
| `fix/audit-findings` | `af2abcf` | 27 atomic audit remediation commits + screenshot temp-dir redirect |
| `feat/m1-schema-recorder` | `95363df` | Local head (ahead 1 of `origin/feat/m1-schema-recorder` @ `379fdc4`) |
| `feat/quant-rvol-gate-audit` | `3e496a6` | Calendar-driven `rvol_tod`, zero-fill missing bars, `rvol_cum_tod` |
| `feat/continuous-parallel-graceful-restart` | `943e387` | 11 commits: `review_id` isolation, queue/pacer/buckets/dedupe, drain/restart |
| `release/rc1` | `5981881` | **LIVE on `:8001`**; economics & budget wave cutover verified (audit/push pending final swarm) |

## Working-Tree Hygiene Note

As of `2026-12-28`, the repository intentionally retains `50` pre-existing dirty/untracked entries (legacy unmounted UI assets and prior local files). All swarm audit/fix waves avoided modifying protected files (`real_broker.py`, `real_risk.py`, `trading_mode.py`, `daily_loss.py`, live `data/nexus.db`) and those 50 pre-existing entries.
