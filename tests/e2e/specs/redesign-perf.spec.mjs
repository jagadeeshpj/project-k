// L10 QA: DevTools-style perf per workspace (LCP, CLS, JS heap, DOM nodes, requests over an idle window) -> perf.json.
// All eight workspaces load first, then idle together for QA_PERF_IDLE_S (default 60) seconds.
import assert from "node:assert/strict";
import { mkdirSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { startServer, stopServer } from "../lib/server.mjs";
import { attach } from "../lib/devtools.mjs";
import { PORT, WORKSPACES, checker, launch, newPage, settle } from "../lib/redesign.mjs";

const IDLE_S = Number(process.env.QA_PERF_IDLE_S) || 60;
const out = join(process.env.NEXUS_E2E_SCREENSHOT_DIR || join(tmpdir(), "nexus-e2e-screenshots"), "accel", "qa");
const qa = checker("redesign-perf");
let browser;
try {
  const url = await startServer({ port: PORT });
  browser = await launch();
  const runs = [];
  for (const cfg of WORKSPACES) {
    const { context, page } = await newPage(browser, "1366x768");
    const dt = await attach(context, page);
    await page.goto(`${url}/#${cfg.hash}`);
    await settle(page, cfg.hash);
    await page.waitForTimeout(1500); // let LCP/CLS settle
    runs.push({ cfg, context, page, dt, loadRequests: dt.requestCount(), load: await dt.snapshot() });
  }
  const before = runs.map((r) => r.dt.requestCount());
  await new Promise((r) => setTimeout(r, IDLE_S * 1000));
  const result = { generated: new Date().toISOString(), viewport: "1366x768", browser: browser.version(), idleSeconds: IDLE_S, workspaces: {} };
  runs.forEach((r, i) => r.idleRequests = r.dt.requestCount() - before[i]);
  for (const r of runs) {
    const after = await r.dt.snapshot();
    result.workspaces[r.cfg.name] = { atLoad: r.load, afterIdle: after, loadRequests: r.loadRequests, idleRequests: r.idleRequests, idleRequestsPerMin: +(r.idleRequests * 60 / IDLE_S).toFixed(1) };
    await qa.check(`#${r.cfg.hash}: LCP recorded and <= 2500 ms`, async () => { assert.ok(after.lcpMs != null, "no LCP entry"); assert.ok(after.lcpMs <= 2500, `LCP ${after.lcpMs} ms`); });
    await qa.check(`#${r.cfg.hash}: CLS <= 0.1`, async () => assert.ok(after.cls <= 0.1, `CLS ${after.cls}`));
    await qa.check(`#${r.cfg.hash}: heap/DOM metrics collected via CDP`, async () => assert.ok(after.jsHeapUsedMB > 0 && after.domNodes > 0));
    await qa.check(`#${r.cfg.hash}: JS heap grew <= 20 MB over idle`, async () => assert.ok(after.jsHeapUsedMB - r.load.jsHeapUsedMB <= 20, `grew ${(after.jsHeapUsedMB - r.load.jsHeapUsedMB).toFixed(1)} MB`));
    await r.context.close();
  }
  mkdirSync(out, { recursive: true });
  writeFileSync(join(out, "perf.json"), JSON.stringify(result, null, 2));
  console.log("wrote " + join(out, "perf.json"));
  for (const [n, w] of Object.entries(result.workspaces)) console.log(`${n}: LCP ${w.afterIdle.lcpMs}ms CLS ${w.afterIdle.cls} heap ${w.afterIdle.jsHeapUsedMB}MB nodes ${w.afterIdle.domNodes} idle-req/min ${w.idleRequestsPerMin}`);
} finally {
  await browser?.close();
  await stopServer();
  qa.done();
}
