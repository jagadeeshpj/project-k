import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { existsSync, mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { chromium } from "playwright";
import { startServer, stopServer, removeDir } from "../lib/server.mjs";
import { collectConsole, assertNoOverflow, shot, VIEWPORTS } from "../lib/checks.mjs";

const root = resolve(import.meta.dirname, "..", "..", "..");
const py = [join(root, ".venv", "Scripts", "python.exe"), join(root, "..", "project-k-main", ".venv", "Scripts", "python.exe")].find(existsSync) || process.env.NEXUS_TEST_PYTHON;
const dir = mkdtempSync(join(tmpdir(), "nexus-l4-"));
const db = join(dir, "paper.db");
let browser;
try {
  const url = await startServer({ port: 8774, db });
  execFileSync(process.env.NEXUS_TEST_PYTHON || py, ["-I", join(root, "tests", "e2e", "specs", "l4-seed.py"), db], { stdio: "pipe" });
  browser = await chromium.launch({ channel: "msedge" });
  const page = await browser.newPage({ viewport: VIEWPORTS["1366x768"] });
  const log = collectConsole(page);
  await page.goto(url + "/#decisions");
  await page.locator("#connection").filter({ hasText: "Backend stream connected" }).waitFor();
  const ws = page.locator("#ws-decisions");
  await ws.locator(".dc-table tbody tr").first().waitFor();
  assert.equal(await ws.locator(".dc-table tbody tr").count(), 5, "five seeded decisions");
  assert.match(await ws.innerText(), /▲ BUY/);
  // filters
  await ws.locator("#dc-type").selectOption("HOLD");
  assert.equal(await ws.locator(".dc-table tbody tr").count(), 2);
  await ws.locator("#dc-type").selectOption("");
  await ws.locator("#dc-sym").fill("rel");
  assert.equal(await ws.locator(".dc-table tbody tr").count(), 1);
  await ws.locator("#dc-sym").fill("INFY");
  // detail
  await ws.locator(".dc-table tbody tr").first().locator("button").click();
  await ws.getByText("Specialist reviews").waitFor();
  const text = (await ws.innerText()).toLowerCase();
  for (const t of ["Momentum", "Critical Review", "https://example.com/infy-results", "Valuation stretched", "Earnings data is stale", "not recorded", "Earlier decisions for INFY"]) assert.ok(text.includes(t.toLowerCase()), `detail shows ${t}`);
  await ws.locator(".gp").waitFor();
  assert.match(await ws.locator(".gp").innerText(), /HOLD[\s\S]*STALE|data STALE/);
  assert.match(await ws.locator(".gp").innerText(), /AI cannot clear|not proof/);
  for (const size of ["1366x768", "1920x1080"]) { await page.setViewportSize(VIEWPORTS[size]); await assertNoOverflow(page); }
  await page.setViewportSize(VIEWPORTS["1366x768"]);
  await shot(page, "accel", "l4", "decisions-all", "1366x768");
  await ws.locator("#dc-sym").fill("");
  // timeline
  await page.goto(url + "/#decisions/timeline");
  await ws.locator(".dc-timeline li").first().waitFor();
  assert.equal(await ws.locator(".dc-timeline li").count(), 5);
  await shot(page, "accel", "l4", "decisions-timeline", "1366x768");
  // holds
  await page.goto(url + "/#decisions/holds");
  await ws.getByText("Unverified leak").waitFor();
  assert.match(await ws.innerText(), /INSUFFICIENT_DATA/);
  await page.setViewportSize(VIEWPORTS["1920x1080"]);
  await assertNoOverflow(page);
  await shot(page, "accel", "l4", "decisions-holds", "1920x1080");
  // gate panel states via the exported contract
  const states = await page.evaluate(async () => {
    const { mountGatePanel } = await import("/assets/ws/gate-panel.js");
    const out = {};
    for (const s of ["RELIANCE", "NOSUCH", "WIPRO"]) { const d = document.createElement("div"); await mountGatePanel(d, s); out[s] = d.textContent; }
    return out;
  });
  assert.match(states.RELIANCE, /PASS/);
  assert.match(states.NOSUCH, /manual BUY is blocked until an analysis exists/);
  assert.match(states.WIPRO, /Blocked issuer-wide/);
  assert.ok(!/Earnings/.test(states.WIPRO), "held issuer details withheld");
  assert.deepEqual(log.errors, [], "console errors");
  console.log("l4 decisions OK");
} finally {
  await browser?.close();
  await stopServer();
  removeDir(dir);
}
