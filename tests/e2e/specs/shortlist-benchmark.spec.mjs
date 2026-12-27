// T1 (UI): time from navigation to the first visible shortlist row, 10 navigations on the full synthetic 5000 x 260 fixture universe.
// Merges t1_ui through `scripts/benchmark_shortlist.py --merge-ui`. Run the benchmark script first so a report exists.
// By default the merge runs on a temp copy of the newest docs/benchmarks report so the tracked files stay untouched; NEXUS_BENCHMARK_WRITE_DOCS=1 merges into docs/benchmarks itself.
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { copyFileSync, existsSync, mkdirSync, mkdtempSync, readdirSync, statSync, writeFileSync } from "node:fs";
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
    await page.goto(`${url}/#home`);  // #mission redirects to Home; the shortlist panel lives in its collapsed System Details
    await page.locator("#home-system-details > summary").click();
    await page.locator("#ws-home [data-testid=shortlist-row]").first().waitFor({ timeout: 30000 });
    samples.push(Date.now() - started);
    await context.close();
  }
  const sorted = [...samples].sort((a, b) => a - b);
  const pct = (p) => sorted[Math.min(sorted.length - 1, Math.ceil(p * sorted.length) - 1)];  // nearest rank
  const result = { samples_ms: samples, p50_ms: pct(0.5), p95_ms: pct(0.95), pass: pct(0.95) <= 2000 };
  const file = join(dir, "ui.json");
  writeFileSync(file, JSON.stringify(result));
  const docs = join(root, "docs", "benchmarks");
  let out = docs;
  if (process.env.NEXUS_BENCHMARK_WRITE_DOCS !== "1") {  // merge into a temp copy of the newest report, not the tracked docs
    out = join(dir, "benchmarks");
    mkdirSync(out);
    const newest = readdirSync(docs).filter((f) => /^proactive-shortlisting-.*\.json$/.test(f)).map((f) => ({ f, t: statSync(join(docs, f)).mtimeMs })).sort((a, b) => b.t - a.t)[0];
    assert.ok(newest, "a proactive-shortlisting report exists in docs/benchmarks");
    copyFileSync(join(docs, newest.f), join(out, newest.f));
    if (existsSync(join(docs, newest.f.replace(/\.json$/, ".md")))) copyFileSync(join(docs, newest.f.replace(/\.json$/, ".md")), join(out, newest.f.replace(/\.json$/, ".md")));
  }
  execFileSync(py, ["-I", join(root, "scripts", "benchmark_shortlist.py"), "--merge-ui", file, "--out", out], { cwd: root, stdio: "inherit" });
  console.log("T1 UI", JSON.stringify({ rows, ...result }));
  assert.ok(result.pass, `first shortlist row p95 ${result.p95_ms} ms exceeds 2000 ms`);
  console.log("shortlist-benchmark OK");
} finally {
  await browser?.close();
  await stopServer();
  removeDir(dir);
}
