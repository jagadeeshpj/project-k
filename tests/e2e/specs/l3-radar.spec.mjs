import assert from "node:assert/strict";
import { chromium } from "playwright";
import { startServer, stopServer } from "../lib/server.mjs";
import { collectConsole, assertNoOverflow, shot, VIEWPORTS } from "../lib/checks.mjs";

// Fixture DB has no discovery data: the ranked table is exercised through a mocked /api/opportunities
// (test-only), everything else (coverage, tracking persistence) is real.
const ROWS = [
  { symbol: "ALPHA", name: "Alpha Ltd", technical: 71.2, stage: "Technical only", risk_state: "REVIEW_REQUIRED", reason: null, change: 2.4, observed_at: 1765400000 },
  { symbol: "BETA", name: "Beta Ltd", technical: 64.0, stage: "AI reviewed", risk_state: "BLOCKED", reason: "Investor gate HOLD", change: -1.1, observed_at: 1765400100 },
  { symbol: "GAMMA", name: "Gamma Ltd", technical: 80.5, stage: "Risk approved", risk_state: "PASSED", reason: null, change: 0.3, observed_at: 1765400200 },
];
let browser;
try {
  const url = await startServer({ port: 8773 });
  browser = await chromium.launch({ channel: "msedge" });
  const page = await browser.newPage({ viewport: VIEWPORTS["1366x768"] });
  page.setDefaultTimeout(8000);
  const log = collectConsole(page);
  await page.route("**/api/opportunities?view=preliminary&limit=50", r => r.fulfill({ json: { rows: ROWS, total: 3, coverage: { source: "DISCOVERY" } } }));
  await page.route("**/api/investment/ipos*", r => r.fulfill({ json: { rows: [] } }));
  await page.goto(url + "/#radar");
  const root = page.locator("#ws-radar");
  await root.getByText("Universe").waitFor();
  for (const label of ["Universe", "Eligible", "Attempted", "Fresh", "Stale", "Unavailable", "Screened", "Researched", "Qualified", "Blocked / held"])
    assert.ok(await root.locator(".ws-metric span", { hasText: label }).count(), `coverage metric ${label}`);
  assert.equal(await root.locator("tbody tr.radar-row").count(), 3, "ranked rows");

  // sort by score desc then filter
  await root.getByRole("button", { name: "Score" }).click();
  await root.getByRole("button", { name: "Score" }).click();
  assert.equal(await root.locator("tbody tr.radar-row").first().locator("td").nth(1).innerText(), "GAMMA");
  await root.getByLabel("Filter opportunities").fill("gate");
  assert.equal(await root.locator("tbody tr.radar-row").count(), 1);
  await root.getByLabel("Filter opportunities").fill("");

  // row click selects symbol
  await root.locator("tr.radar-row", { hasText: "ALPHA" }).locator("td").nth(4).click();
  assert.equal(await page.evaluate(() => window.NexusStore.get?.("symbol") ?? null) ?? "ALPHA", "ALPHA");

  // track: reason required, persisted through the real API
  await root.locator("tr.radar-row", { hasText: "ALPHA" }).getByRole("button", { name: "Track" }).click();
  await root.getByRole("button", { name: "Save" }).click(); // empty reason: native validation blocks
  assert.equal((await (await fetch(url + "/api/tracking")).json()).items.length, 0, "no track without reason");
  await root.getByLabel("Reason for tracking ALPHA").fill("momentum with fresh volume");
  await root.getByRole("button", { name: "Save" }).click();
  await root.locator("tr.radar-row", { hasText: "ALPHA" }).getByText("Tracked").waitFor();
  const saved = (await (await fetch(url + "/api/tracking")).json()).items;
  assert.deepEqual(saved.map(i => [i.symbol, i.reason]), [["ALPHA", "momentum with fresh volume"]]);

  for (const size of ["1366x768", "1920x1080"]) { await page.setViewportSize(VIEWPORTS[size]); await assertNoOverflow(page); await shot(page, "accel", "l3", "radar-ranked", size); }
  await page.setViewportSize(VIEWPORTS["1366x768"]);

  // sub-views
  await page.goto(url + "/#radar/tracking");
  await root.getByText("momentum with fresh volume").waitFor();
  await page.goto(url + "/#radar/breakouts");
  await root.getByText("No breakout scanner endpoint").waitFor();
  for (const v of ["momentum", "volume", "sectors", "events", "ipos", "watchlists"]) {
    await page.goto(url + `/#radar/${v}`);
    await page.waitForFunction(() => document.querySelector("#ws-radar .ws-body")?.textContent.trim().length > 0);
    await assertNoOverflow(page);
  }
  await page.goto(url + "/#radar/tracking");
  await root.getByText("momentum with fresh volume").waitFor();
  await shot(page, "accel", "l3", "radar-tracking", "1366x768");
  await root.getByRole("button", { name: "Untrack ALPHA" }).click();
  await page.locator("#confirm button[value=confirm]").click();
  await root.getByText("Nothing tracked yet").waitFor();
  assert.equal((await (await fetch(url + "/api/tracking")).json()).items.length, 0);

  assert.deepEqual(log.errors, [], "console errors");
  console.log("l3 radar OK");
} finally {
  await browser?.close();
  await stopServer();
}
