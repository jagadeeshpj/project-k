// Proactive shortlisting workflow on the synthetic fixture universe (NEXUS_SHORTLIST_FIXTURES=1): no network, mock AI at the Engine.review seam.
// Run: node tests/e2e/run.mjs tests/e2e/specs/shortlist-workflow.spec.mjs   (E2E_PORT overrides 8819)
import assert from "node:assert/strict";
import { mkdtempSync } from "node:fs";
import { DatabaseSync } from "node:sqlite";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { startServer, stopServer, removeDir } from "../lib/server.mjs";
import { collectConsole, assertNoOverflow, ALL_VIEWPORTS } from "../lib/checks.mjs";
import { launch } from "../lib/redesign.mjs";

const PORT = Number(process.env.E2E_PORT) || 8819;
const ROLES = ["Momentum", "News", "Fundamental Research", "Quantitative", "Critical Review"];
const FRESHNESS = ["FRESH", "AGING", "STALE", "BLOCKED", "UNAVAILABLE"];
const dir = mkdtempSync(join(tmpdir(), "nexus-sl-"));
const db = join(dir, "paper.db");
const env = { NEXUS_FIXTURE_SYMBOLS: "1500", NEXUS_FIXTURE_SESSIONS: "140", NEXUS_FIXTURE_CHUNK: "100", NEXUS_FIXTURE_AI_LATENCY_MS: "4000", NEXUS_FIXTURE_POLL_S: "3" };
let browser, url;

const get = async (path) => (await fetch(url + path)).json();
const telemetry = () => get("/api/shortlist/telemetry");
async function until(what, fn, { timeout = 120000, every = 250 } = {}) {
  const end = Date.now() + timeout;
  let last;
  while (Date.now() < end) { last = await fn(); if (last) return last; await delay(every); }
  throw new Error(`timed out waiting for ${what}`);
}
const counts = () => {  // exact DB counts for the no-duplicates-after-recovery check
  // query_only (not readOnly) + retry: Windows WAL sharing with the server sporadically gives SQLITE_IOERR
  for (let attempt = 0; ; attempt++) {
    const c = new DatabaseSync(db, { timeout: 10000 });
    try {
      c.exec("PRAGMA query_only=ON");
      const n = (t) => c.prepare(`SELECT COUNT(*) AS n FROM ${t}`).get().n;
      return { outcomes: n("shortlist_outcomes"), research: n("shortlist_research"), research_runs: n("research_runs"), orders: n("orders"), decisions: n("decisions") };
    } catch (e) { if (attempt >= 5 || !/disk I\/O/.test(e.message)) throw e; Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 300); }
    finally { c.close(); }
  }
};

try {
  url = await startServer({ port: PORT, db, shortlist: true, env });
  browser = await launch();
  const page = await (await browser.newContext({ viewport: ALL_VIEWPORTS["1366x768"] })).newPage();
  const log = collectConsole(page);
  await page.goto(url + "/#home");
  await page.locator("#home-system-details > summary").click();
  const panel = page.locator("#ws-home [data-testid=shortlist-panel]");
  await panel.waitFor();
  const text = (id) => panel.locator(`[data-testid=${id}]`).innerText();

  // 1. progress is visible while the first cycle runs: scanned count increases, stage is RUNNING, then IDLE
  const scans = new Set(), stages = new Set();
  let lastScan = "", lastStage = "", lastErr = "";
  const end = Date.now() + 120000;
  let done = false;
  while (Date.now() < end && !done) {
    try {
      const [scan, stage] = [await text("scan-progress"), await text("stage")];
      lastScan = scan; lastStage = stage;
      const m = /^(\d+) scanned, (\d+) remaining of (\d+)/.exec(scan);
      if (m) scans.add(Number(m[1]));
      stages.add(stage.split(" · ")[0].toUpperCase());
      done = Boolean(m && Number(m[2]) === 0 && Number(m[3]) === 1500);
    } catch (e) { lastErr = e.message; }
    if (!done) await delay(200);
  }
  if (!done) {
    const t = await telemetry().catch(() => ({}));
    throw new Error(`timed out waiting for scan to finish (lastScan=${JSON.stringify(lastScan)}, lastStage=${JSON.stringify(lastStage)}, stage1=${JSON.stringify(t.stage1)}, pipeline=${JSON.stringify(t.pipeline)}, err=${lastErr})`);
  }
  assert.ok(scans.size >= 2, `scanned count increased over time: ${[...scans]}`);
  // RUNNING is set only for an instant before the scan reports STAGE1; either one proves an active cycle was shown
  assert.ok([...stages].some((x) => x === "RUNNING" || /^STAGE\d/.test(x)), `active stage observed: ${[...stages]}`);
  assert.match(await text("monitoring-state"), /^ACTIVE/);

  // 2. saved shortlist rows appear with freshness labels
  await panel.locator("[data-testid=shortlist-row]").first().waitFor({ timeout: 30000 });
  const fresh = await panel.locator("[data-testid=shortlist-row]").evaluateAll((rows) => rows.map((r) => r.dataset.freshness));
  assert.ok(fresh.length >= 1 && fresh.every((f) => FRESHNESS.includes(f)), `freshness labels: ${fresh}`);
  for (const hz of ["intraday", "swing", "short_term"]) {  // a horizon tab is its own ranking
    await panel.locator(`[data-testid=horizon-tab-${hz}]`).click();
    await page.waitForFunction(() => document.querySelector("[data-testid=shortlist-row]") != null, null, { timeout: 15000 });
  }

  // 3. the first AI task shows the five specialist roles, and a reviewed row is published
  await panel.locator("[data-testid^=ai-role-]").first().waitFor({ timeout: 120000 });
  const chips = await panel.locator("[data-testid^=ai-role-]").evaluateAll((e) => e.map((x) => x.dataset.testid.slice("ai-role-".length)));
  assert.deepEqual(chips.sort(), [...ROLES].sort(), "five role chips");
  const reviewed = await until("a published row with research", async () => {
    const { rows } = await get("/api/shortlist");
    return rows.find((r) => r.research);
  }, { timeout: 180000 });
  assert.ok(reviewed.research.status && reviewed.research.fingerprint, "published research carries its status and evidence fingerprint");

  // 4. decisions list their evidence; usage fields are rendered
  const t = await telemetry();
  assert.ok(t.decisions.length > 0, "decisions recorded");
  assert.ok(t.decisions.every((d) => d.evidence?.fingerprint && Array.isArray(d.reasons)), "every decision lists its evidence");
  const items = await panel.locator("[data-testid=decision-item]").count();
  assert.ok(items > 0, "decisions shown");
  const usage = await panel.locator("[data-testid=usage]").innerText();
  assert.match(usage, /reads 60s/i); assert.match(usage, /calls/i); assert.match(usage, /input tokens/i);

  // 5. layout and console at the three viewports
  for (const key of ["1366x768", "1920x1080", "390x844"]) { await page.setViewportSize(ALL_VIEWPORTS[key]); await assertNoOverflow(page); }
  await page.setViewportSize(ALL_VIEWPORTS["1366x768"]);

  // 6. Emergency Stop: monitoring says so, no AI task is shown or started
  const stop = (active) => fetch(url + "/api/emergency-stop", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ active }) });
  assert.equal((await stop(true)).status, 200);
  await until("EMERGENCY_STOP", async () => (await telemetry()).monitoring.state === "EMERGENCY_STOP");
  for (let i = 0; i < 12; i++) { assert.equal((await telemetry()).ai.current, null, "ai.current stays null under Emergency Stop"); await delay(500); }
  await page.waitForFunction(() => /EMERGENCY/i.test(document.querySelector("[data-testid=monitoring-state]")?.textContent ?? ""), null, { timeout: 15000 });
  assert.equal(await panel.locator("[data-testid^=ai-role-]").count(), 0, "no role chips under Emergency Stop");

  // 7. graceful stop and restart on the same DB: an APP_CLOSED gap, no duplicate decisions/outcomes/orders
  await delay(5000);  // let any in-flight cycle finish writing
  const before = counts();
  await fetch(url + "/__e2e/shutdown", { method: "POST" });
  await until("server exit", async () => !(await fetch(url + "/api/health", { signal: AbortSignal.timeout(500) }).catch(() => null))?.ok, { timeout: 60000 });
  await stopServer();
  url = await startServer({ port: PORT, db, shortlist: true, env });
  const gaps = await until("recovery gap", async () => { const g = (await get("/api/shortlist/gaps")).gaps; return g.length ? g : null; }, { timeout: 30000 });
  assert.equal(gaps[0].kind, "APP_CLOSED", `gap kind ${gaps[0].kind}`);
  await page.goto(url + "/#home");
  const sysDetails = page.locator("#home-system-details");
  if (!(await sysDetails.evaluate((d) => d.open))) await sysDetails.locator("> summary").click();
  await panel.waitFor();
  await page.waitForFunction(() => /gap/i.test(document.querySelector("[data-testid=monitoring-state]")?.textContent ?? ""), null, { timeout: 30000 });
  assert.equal(((await get("/api/shortlist/telemetry")).monitoring.gaps ?? []).some((g) => g.kind === "APP_CLOSED"), true, "gap reported as APP_CLOSED");
  await delay(3000);
  const after = counts();
  assert.deepEqual(after, before, "recovery adds no outcomes, research, runs, orders or decisions (Emergency Stop is still on)");
  await stop(false);

  // 8. console: only the harness network-guard failures are tolerated
  assert.deepEqual(log.errors.filter((e) => !/Failed to load resource|ERR_CONNECTION_REFUSED/.test(e)), [], "console errors");
  console.log("shortlist-workflow OK", JSON.stringify({ scans: scans.size, chips: chips.length, decisions: t.decisions.length, before }));
} finally {
  await browser?.close();
  await stopServer();
  removeDir(dir);
}
