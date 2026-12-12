# E2E harness

Each lane owns `tests/e2e/specs/<lane>.spec.mjs` (plain node + `node:assert`, Playwright on Edge).

Run: `node tests/e2e/run.mjs [spec...]` (no args = every `*.spec.mjs`). Exit code is non-zero on failure or when no specs are found; each spec has a timeout (`E2E_SPEC_TIMEOUT_MS`, default 300000).

Skeleton:

    import { chromium } from "playwright";
    import { startServer, stopServer } from "../lib/server.mjs";
    import { collectConsole, assertNoOverflow, shot, VIEWPORTS } from "../lib/checks.mjs";
    import { runAxe } from "../lib/a11y.mjs";
    const url = await startServer({ port: 8770 + LANE });   // 8765/8766/8767/8001 are refused
    ... finally { await browser.close(); await stopServer(); }

- Server: `scripts/e2e_server.py` runs fixture market data on a fresh temp DB (never the real one) and an
  in-process AI mock (`MockTransport`, reply `MOCK_AI_REPLY`). `%LOCALAPPDATA%`/`%APPDATA%` are redirected into the
  temp dir (the server exits if a `.dpapi` file is already there), a socket guard refuses any non-loopback host, and
  intelligence/Upstox fetch and websocket entry points raise. `data/nexus.db` is refused. `server.mjs` creates the
  temp dir, refuses a busy port, and deletes the dir after stopping. Python is `.venv\Scripts\python.exe` (repo or sibling `project-k-main`), or `NEXUS_TEST_PYTHON`.
- Ports: 8770 + lane number. Always call `stopServer()` (kills only its own child).
- `checks.mjs`: `collectConsole`, `assertNoOverflow`, `shot(page, wave, lane, name, viewport)` ->
  `docs/redesign/screenshots/<wave>/<lane>/<name>-<key>.png` (key must be an `ALL_VIEWPORTS` key, else it throws), `VIEWPORTS` (3 main) / `ALL_VIEWPORTS` (7, baseline names: `1366x768-125pct` is 1093x614 @1.25, `1366x768-150pct` is 911x512 @1.5; use `browser.newContext({viewport, deviceScaleFactor})`).
- `visual.mjs`: `compare(a, b, {maskRects})` returns the differing-pixel ratio; assert it is <= 0.001.
  Mask the clock region with `maskRects: [{x,y,width,height}]`.
- `a11y.mjs`: `runAxe(page)` returns `{violations:[{id,impact,nodes}]}`, or `{skipped:true}` if axe-core is missing
  (`npm install --no-save axe-core`). `assertNoAxeViolations(result, {impacts})` throws on skipped (unless
  `E2E_ALLOW_NO_AXE=1`) or on critical/serious violations.
- The worktree needs `node_modules`: junction it to the main repo's (`mklink /J node_modules ..\project-k-main\node_modules`).

## Demo dataset (manual testing only)
- `scripts\demo_server.cmd` starts the fixture server on http://127.0.0.1:8790 with a temp DB seeded by `scripts/demo_seed.py` (`NEXUS_DEMO_SEED=1`); Ctrl+C stops it.
- Seeded: 20 NSE symbols x ~2y simulated daily bars (Forecast), a screening run (Radar), decisions/events/verdicts (Mission, Decisions), 3 paper positions (Guardian).
- Every row is tagged `DEMO_SIMULATED` / `[DEMO]`; forecast responses are labelled `[DEMO SIMULATED DATA]`. Specs use `startServer({ port, demo: true })`.
- Seed and purge refuse `data/nexus.db` and any DB outside the OS temp dir: `python scripts/demo_purge.py --db <temp db>` removes every demo row.
- Default fixture behaviour is unchanged unless `NEXUS_DEMO_SEED=1`.
