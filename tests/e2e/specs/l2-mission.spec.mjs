import assert from "node:assert/strict";
import { chromium } from "playwright";
import { startServer, stopServer } from "../lib/server.mjs";
import { collectConsole, assertNoOverflow, shot, VIEWPORTS } from "../lib/checks.mjs";

let browser;
const post = (url, path, body) => fetch(`${url}/api/${path}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body ?? {}) });
try {
  const url = await startServer({ port: Number(process.env.E2E_PORT) || 8818 });
  assert.equal((await (await fetch(url + "/api/dashboard")).json()).quote_source, "SIMULATED", "fixture mode");
  browser = await chromium.launch({ channel: "msedge" });
  const page = await browser.newPage({ viewport: VIEWPORTS["1366x768"] });
  const log = collectConsole(page);
  await page.goto(url + "/#mission");
  const ws = page.locator("#ws-mission");
  await ws.locator(".ws-metric").first().waitFor();

  // empty fixture: honest states, no invented activity
  assert.equal(await ws.locator(".ws-metric").count(), 8, "8 summary metrics");
  assert.match(await ws.innerText(), /No activity events recorded yet|No AI tasks running/);
  assert.match(await ws.locator(".mission-pipeline").innerText(), /Universe[\s\S]*Blocked/i);

  // real decision from the fixture consensus engine renders as a briefing row linking to #decisions
  assert.equal((await post(url, "decisions/INFY")).status, 200);
  await page.reload();
  const row = ws.locator("a.brief-row").first();
  await row.waitFor();
  assert.match(await row.innerText(), /INFY[\s\S]*(BUY|SELL|HOLD|WAIT|REJECT)/);
  assert.equal(await row.getAttribute("href"), "#decisions");
  await ws.locator("table a[href='#radar']").first().waitFor();
  assert.ok(await ws.locator("table a[href='#radar']").count() >= 1, "top opportunities link to #radar");

  // backend refusal text is shown verbatim: start via API behind the UI's back, then click Start
  await ws.locator("#m-start").waitFor();
  assert.equal((await post(url, "sessions", {})).status, 200);
  await ws.locator("#m-start").click();
  await ws.locator(".mission-msg.bad").filter({ hasText: "End the active session first" }).waitFor();

  // session + research appear as real activity
  await ws.locator(".feed li", { hasText: "Trading session started" }).first().waitFor({ timeout: 15000 });
  await ws.locator("#m-research").click();
  await ws.locator(".mission-msg", { hasText: "Research started" }).waitFor();
  await ws.locator(".task", { hasText: "RESEARCH" }).first().waitFor({ timeout: 15000 });
  await ws.locator(".feed li", { hasText: "research" }).first().waitFor();
  assert.match(await ws.locator("#m-stop").getAttribute("id"), /m-stop/);

  // pause -> resume -> two-step stop (no confirm())
  await ws.locator("#m-pause:not([disabled])").click();
  await ws.locator("#m-resume").waitFor();
  await ws.locator("#m-resume").click();
  await ws.locator("#m-pause").waitFor();
  await ws.locator("#m-stop").click();
  await ws.locator("#m-stop-no").click();
  await ws.locator("#m-stop").waitFor();
  await ws.locator("#m-stop").click();
  await ws.locator("#m-stop-yes").click();
  await ws.locator(".mission-msg", { hasText: "Session end applied" }).waitFor();

  // Ask NEXUS dispatches nexus:buddy-open
  await page.evaluate(() => { window.__buddy = 0; addEventListener("nexus:buddy-open", () => window.__buddy++); });
  await ws.locator("#m-ask").click();
  assert.equal(await page.evaluate(() => window.__buddy), 1);

  // shortlist region (T18): the plain fixture server has the routes but no worker -> honest INACTIVE/empty state; with stubbed routes the panel mounts, wakes once per open, banner on outage
  await ws.locator(".mission-shortlist").waitFor();
  await ws.locator("[data-testid=shortlist-panel]").waitFor();
  const idle = await ws.locator(".mission-shortlist").innerText();
  assert.match(idle, /MONITORING INACTIVE/, "no worker in fixture mode: monitoring is inactive");
  assert.match(idle, /No shortlist for this horizon yet/, "empty shortlist is stated, not invented");
  let wakes = 0, down = false;
  const tel = { pipeline: { stage: "STAGE3", window: "after_market" }, monitoring: { state: "ACTIVE", gaps: [] }, stage1: {}, tracked: {}, next: {}, last_ok: {}, usage: {}, data: {}, speed: {} };
  await page.route("**/api/shortlist/wake", r => { wakes++; r.fulfill({ json: { ok: true } }); });
  await page.route("**/api/shortlist/telemetry", r => r.fulfill({ json: tel }));
  await page.route("**/api/shortlist?*", r => r.fulfill({ json: { revision: 1, rows: [] } }));
  await page.goto(url + "/#terminal"); await page.goto(url + "/#mission");
  await page.locator("#ws-mission [data-testid=shortlist-panel]").waitFor();
  assert.equal(wakes, 1, "wake once per view open");
  assert.match(await page.locator("[data-testid=market-closed-note]").innerText(), /monitoring inactive/i);
  await page.route("**/api/**", r => r.abort());
  await page.evaluate(() => { fetch("/api/dashboard").catch(() => {}); fetch("/api/dashboard").catch(() => {}); });
  await page.locator("[data-testid=backend-banner]").waitFor();
  assert.match(await page.locator("[data-testid=backend-banner]").innerText(), /NEXUS backend is not running/);
  await page.unrouteAll({ behavior: "ignoreErrors" });

  // layout
  for (const size of ["1366x768", "1920x1080"]) {
    await page.setViewportSize(VIEWPORTS[size]);
    await assertNoOverflow(page);
    await shot(page, "accel", "l2", "mission", size);
  }
  assert.deepEqual(log.errors.filter(e => !/409|ERR_FAILED|Failed to load resource/.test(e)), [], "console errors");
  console.log("l2-mission OK");
} finally {
  await browser?.close();
  await stopServer();
}
