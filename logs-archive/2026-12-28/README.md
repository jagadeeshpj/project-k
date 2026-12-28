# NEXUS PRO Logs Archive — 2026-12-28

Sanitized snapshot of NEXUS PRO runtime, performance, audit-chain, and SQLite log tables exported read-only from `release/rc1` (`058bfb9`).

> **Note on secret redaction:** All exported files were scanned and redacted for `AIza`, `gsk_`, `sk-`, `ghp_`, JWT (`eyJ...`), `Bearer` tokens, and `api_key`/`secret`/`password`/`token` key-value assignments.

## Local Log Locations

| Log Type | Local Location | Notes |
|---|---|---|
| HTTP & client perf logs | `data/perf-logs/perf-YYYYMMDD.jsonl` | Daily IST rotation, 7-day retention (`backend/perf_log.py`) |
| Audit-chain checkpoints | `data/audit-checkpoints/checkpoints.jsonl` | Off-DB chain head every 50 events + clean shutdown |
| Process heartbeat | `data/nexus.monitor` | Single JSON overwritten every 30s |
| SQLite log tables | `data/nexus.db` (`audit_log`, `workstation_events`, `ai_router_attempts`, `worker_checkpoints`, `shortlist_cycles`, `shortlist_gaps`) | Read-only snapshots archived in `db-logs/` below |
| Uvicorn console output | Antigravity task logs (`task-7167.log`, `task-7331.log`) | Stdlib `logging` and uvicorn do **not** currently write a `.log` file inside the repo |
| Raw market tick archive | `data/market/v1/date=YYYY-MM-DD/venue=*/source=upstox/` | Excluded from Git (~101.6 MB, 29,741 `.jsonl.zst` parts + 4 manifests) |

## Archived Files

| File | Source | Bytes | Rows / Lines |
|---|---|---:|---:|
| `perf-logs/perf-20261222.jsonl` | `c:\Users\PJ\Downloads\Project-k\data\perf-logs\perf-20261222.jsonl` | 464,110 | 3,689 lines |
| `perf-logs/perf-20261227.jsonl` | `c:\Users\PJ\Downloads\Project-k\data\perf-logs\perf-20261227.jsonl` | 1,577,507 | 12,307 lines |
| `perf-logs/perf-20261228.jsonl` | `c:\Users\PJ\Downloads\Project-k\data\perf-logs\perf-20261228.jsonl` | 3,150,836 | 24,672 lines |
| `audit-checkpoints/checkpoints.jsonl` | `c:\Users\PJ\Downloads\Project-k\data\audit-checkpoints\checkpoints.jsonl` | 45,171 | 341 lines |
| `runtime/nexus.monitor.json` | `c:\Users\PJ\Downloads\Project-k\data\nexus.monitor` | 110 | 1 lines |
| `runtime/uvicorn-prev-5981881.txt` | `C:\Users\PJ\.gemini\antigravity\brain\923c84d7-ab29-45e9-af4b-547e70c5e6c8\.system_generated\tasks\task-7167.log` | 70,158 | 912 lines |
| `runtime/uvicorn-live-058bfb9.txt` | `C:\Users\PJ\.gemini\antigravity\brain\923c84d7-ab29-45e9-af4b-547e70c5e6c8\.system_generated\tasks\task-7331.log` | 32,516 | 428 lines |
| `db-logs/audit_log_all.jsonl.gz` | `data/nexus.db:audit_log` | 1,635,330 | 18,007 rows |
| `db-logs/workstation_events_all.jsonl.gz` | `data/nexus.db:workstation_events` | 344,805 | 12,445 rows |
| `db-logs/ai_router_attempts_all.jsonl` | `data/nexus.db:ai_router_attempts` | 428,037 | 1,533 rows |
| `db-logs/shortlist_cycles_all.jsonl` | `data/nexus.db:shortlist_cycles` | 276,131 | 337 rows |
| `db-logs/shortlist_gaps_all.jsonl` | `data/nexus.db:shortlist_gaps` | 7,989 | 52 rows |
| `db-logs/worker_checkpoints.json` | `data/nexus.db:worker_checkpoints` | 1,959 | 7 rows |

## Intentionally Excluded from Git

- `data/market/v1/` (~101.6 MB across 29,741 `.jsonl.zst` tick parts + 4 `manifest.json` files = 17.7 MB)
- `data/nexus.db*` (~455.9 MB binary SQLite database, WAL/SHM, and pre-migrate copies)
- `data/backups/` (~3.17 GB local SQLite backups)
- `camera-assessment/evidence/*.log` (unrelated camera assessment logs)

## Redactions Applied

```json
{
  "AIza": 0,
  "gsk": 0,
  "sk": 0,
  "ghp": 0,
  "jwt": 0,
  "bearer": 0,
  "kv_secret": 0
}
```
