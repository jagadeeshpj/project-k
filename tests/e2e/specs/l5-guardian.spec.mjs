import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { existsSync, mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { chromium } from "playwright";
import { startServer, stopServer, removeDir } from "../lib/server.mjs";
import { collectConsole, assertNoOverflow, shot, VIEWPORTS } from "../lib/checks.mjs";

const root = resolve(import.meta.dirname, "..", "..", "..");
const py = [join(root, ".venv"), join(root, "..", "project-k-main", ".venv")].map((b) => join(b, "Scripts", "python.exe")).find(existsSync);
const dir = mkdtempSync(join(tmpdir(), "nexus-l5-"));
const db = join(dir, "paper.db");
let browser;
try {
  const url = await startServer({ port: 8775, db });
  // Seed fresh investor-gate PASS verdicts exactly as tests/gate_helpers.seed_pass does, then buy through the real API.
  const symbols = ["INFY", "HDFCBANK", "ICICIBANK"];
  execFileSync(py, ["-I", "-c", `import sys;sys.path[:0]=[r'${root}',r'${root}/tests']
from backend.core import Store
from gate_helpers import seed_pass
s=Store(r'${db}')
[seed_pass(s,x) for x in ${JSON.stringify(symbols)}]`], { cwd: root });
  for (const symbol of symbols) {
    const r = await fetch(url + "/api/orders", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ symbol, side: "BUY", quantity: 1 }) });
    assert.equal(r.status, 200, `BUY ${symbol}: ${await r.text()}`);
  }
  const hold = await fetch(url + "/api/holdings/recorded", { method: "PUT", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ symbol: "TCS", quantity: 3, average_price: "4000.00", thesis: "Long-term compounder" }) });
  assert.equal(hold.status, 200);

  browser = await chromium.launch({ channel: "msedge" });
  const page = await browser.newPage({ viewport: VIEWPORTS["1366x768"] });
  const log = collectConsole(page);
  await page.goto(url + "/#guardian");
  const ws = page.locator("#ws-guardian");
  // paper
  await ws.locator("table.ws-table tbody tr").nth(2).waitFor();
  assert.equal(await ws.locator("table.ws-table tbody tr").count(), 3);
  const text = await ws.innerText();
  for (const s of symbols) assert.ok(text.includes(s), `${s} row`);
  assert.ok(text.includes("PAPER MODE") && text.includes("Concentration by sector"));
  assert.ok(await ws.locator('a[href="#terminal"]').count() >= 3, "terminal links");
  await ws.locator(".g-sym", { hasText: "INFY" }).click();
  await ws.locator(".g-gate").waitFor();
  assert.ok((await ws.locator(".g-detail").innerText()).includes("INFY"));
  for (const size of ["1366x768", "1920x1080"]) { await page.setViewportSize(VIEWPORTS[size]); await assertNoOverflow(page); await shot(page, "accel", "l5", "paper", size); }
  // real
  await page.setViewportSize(VIEWPORTS["1366x768"]);
  await ws.locator('.ws-tabs a[href="#guardian/real"]').click();
  await ws.locator("text=Long-term compounder").waitFor();
  assert.ok((await ws.innerText()).includes("read-only") || (await ws.innerText()).includes("Read-only"));
  assert.equal(await ws.locator("button:not(.g-sym)").count(), 0, "real view has no action buttons");
  for (const size of ["1366x768", "1920x1080"]) { await page.setViewportSize(VIEWPORTS[size]); await assertNoOverflow(page); await shot(page, "accel", "l5", "real", size); }
  // rotation: backend refusal text is shown verbatim
  await page.setViewportSize(VIEWPORTS["1366x768"]);
  await ws.locator('.ws-tabs a[href="#guardian/rotation"]').click();
  await ws.locator("#g-rot-rep").waitFor();
  await ws.locator("#g-rot-rep").fill("TCS");
  await ws.locator("#g-rot-ok").check();
  await ws.locator('button[type="submit"]').click();
  await ws.locator(".g-result.refused").waitFor();
  const refusal = await ws.locator(".g-result.refused").innerText();
  assert.ok(refusal.includes("Rotation requires an authorized real-data paper session"), refusal);
  for (const size of ["1366x768", "1920x1080"]) { await page.setViewportSize(VIEWPORTS[size]); await assertNoOverflow(page); await shot(page, "accel", "l5", "rotation", size); }
  // risk
  await page.setViewportSize(VIEWPORTS["1366x768"]);
  await ws.locator('.ws-tabs a[href="#guardian/risk"]').click();
  await ws.locator("text=Per-trade buy cap").waitFor();
  assert.ok((await ws.innerText()).includes("Gross exposure"));
  for (const size of ["1366x768", "1920x1080"]) { await page.setViewportSize(VIEWPORTS[size]); await assertNoOverflow(page); await shot(page, "accel", "l5", "risk", size); }
  // polling stops when hidden
  await page.evaluate(() => { location.hash = "#mission"; });
  await page.waitForFunction(() => window.NexusStore?.getWorkspace() === "mission");
  let calls = 0;
  page.on("request", (q) => { if (q.url().includes("/api/guardian/")) calls++; });
  await page.waitForTimeout(1500);
  assert.equal(calls, 0, "no guardian requests while hidden");
  // the one deliberate rotation request is refused by the backend (409); the browser logs that as a resource error
  assert.deepEqual(log.errors.filter((e) => !/status of 409/.test(e)), [], "console errors");
  console.log("l5 guardian OK");
} finally {
  await browser?.close();
  await stopServer();
  removeDir(dir);
}
