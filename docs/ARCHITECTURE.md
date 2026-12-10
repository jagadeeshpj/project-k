# Architecture

## Research queue, account views and paper ledger

`backend/research_state.py` uses SQLite to persist a single focused lane and a single broad lane with separate job deadlines. `backend/research.py` executes up to two jobs concurrently. The existing Upstox request budget, AI provider accounting and compliance checks are shared. Agent activity and cancellation read their own job IDs. The paper session and managed-position guardian retain separate lifecycles.

`backend/holdings.py` keeps local records and read-only broker snapshots in dedicated tables. The broker layer projects display fields from allowlisted GET routes after the Upstox static-IP gate. Neither account holdings nor CSV entries become simulated positions. `backend/core.py` checks paper authorization and reserves capital and risk in the same SQLite transaction as a simulated fill.

## Upstox and autonomous paper execution

Version 0.3 defaults to the read-only Upstox provider. `backend/upstox.py` owns HTTPS GET and the single V3 stream. `backend/upstox_secret.py` wraps Windows DPAPI. The quote snapshot distinguishes live, stale and disconnected data. Historical replay is separate from the account execution boundary.

`backend/engine.py` schedules bounded shortlists and an independent position protection loop. The agent transport can read only bounded evidence and produce validated review records. `backend/core.py` enforces an independent transaction gate, risk limits, idempotency and managed stops/targets. Provider credentials are never required by the paper ledger. No live or sandbox order endpoint is exposed.

## Original workstation implementation

The Windows workstation is served by a single loopback FastAPI process. Static browser modules consume JSON and a WebSocket account snapshot. The Financial chart library is served from the pinned local npm package. The chart generator aggregates one deterministic simulation session.

The scanner ranks the available universe and can trigger a bounded batch of parallel deterministic reviews from the application lifespan worker. The five reports and Main Brain outcome are persisted. Missing verified news and company data prevents unanimous approval. There is no path from a stored decision to an order request.

The manual paper route locks the SQLite writer before checking cash, pause state and inventory. It commits orders, request keys, cash, positions and audit activity together. The settings service validates and writes a configuration revision and its previous values in one transaction. The backtest runner operates on an isolated in-memory ledger and cannot write paper account orders.
