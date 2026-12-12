// T1 (UI): time from navigation to the first visible shortlist row, 10 navigations on the full synthetic 5000 x 260 fixture universe.
// Writes docs/benchmarks/<newest>.json t1_ui through `scripts/benchmark_shortlist.py --merge-ui`. Run the benchmark script first so a report exists.
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { existsSync, mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { startServer, stopServer, removeDir } from "../lib/server.mjs";
import { launch, newPage } from "../lib/redesign.mjs";

const root = resolve(import.meta.dirname, "..", "..", "..");
const py = process.env.NEXUS_TEST_PYTHON || [join(root, ".venv"), join(root, "..", "project-k-main", ".venv")].map((b) => join(b, "Scripts", "python.exe")).find(existsSync);
const PORT = Number(process.env.E2E_PORT) || 8819;
const RUNS = 10;
const dir = mkdtempSync(join(tmpdir(), "nexus-slb-"));
let browser;
try {
  const url = await startServer({ port: PORT, db: join(dir, "paper.db"), shortlist: true,
    env: { NEXUS_FIXTURE_AI_LATENCY_MS: "300", NEXUS_FIXTURE_POLL_S: "30" } });  // defaults: 5000 symbols x 260 sessions
  // a saved shortlist must exist (this is the "open the app, see yesterday's list" path): wait for the first cycle to publish
  const end = Date.now() + 240000;
  let rows = 0;
  while (Date.now() < end && !rows) { rows = (await (await fetch(url + "/api/shortlist")).json()).rows.length; if (!rows) await delay(500); }
  assert.ok(rows > 0, "first cycle published rows");
  await delay(5000);
  browser = await launch();
  const samples = [];
  for (let i = 0; i < RUNS; i++) {
    const { context, page } = await newPage(browser, "1366x768");
    const started = Date.now();
    await page.goto(`${url}/#mission`);
    await page.locator("#ws-mission [data-testid=shortlist-row]").first().waitFor({ timeout: 30000 });
    samples.push(Date.now() - started);
    await context.close();
  }
  const sorted = [...samples].sort((a, b) => a - b);
  const pct = (p) => sorted[Math.min(sorted.length - 1, Math.ceil(p * sorted.length) - 1)];  // nearest rank
  const result = { samples_ms: samples, p50_ms: pct(0.5), p95_ms: pct(0.95), pass: pct(0.95) <= 2000 };
  const file = join(dir, "ui.json");
  writeFileSync(file, JSON.stringify(result));
  execFileSync(py, ["-I", join(root, "scripts", "benchmark_shortlist.py"), "--merge-ui", file, "--out", join(root, "docs", "benchmarks")], { cwd: root, stdio: "inherit" });
  console.log("T1 UI", JSON.stringify({ rows, ...result }));
  assert.ok(result.pass, `first shortlist row p95 ${result.p95_ms} ms exceeds 2000 ms`);
  console.log("shortlist-benchmark OK");
} finally {
  await browser?.close();
  await stopServer();
  removeDir(dir);
}
