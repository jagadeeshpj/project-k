// Phase 4 verification: Unified PORTFOLIO workspace (6 KPIs, 1 segmented table, single shared ticket drawer, separated backtests).
import assert from "node:assert/strict";
import { chromium } from "playwright";
import { startServer, stopServer } from "../lib/server.mjs";
import { collectConsole, assertNoOverflow, VIEWPORTS } from "../lib/checks.mjs";

let browser;
try {
  const url = await startServer({ port: 8852 });
  browser = await chromium.launch({ channel: "msedge" });
  const page = await browser.newPage({ viewport: VIEWPORTS["1366x768"] });
  page.setDefaultTimeout(10000);
  const log = collectConsole(page);

  await page.goto(url + "/#portfolio");
  const root = page.locator("#ws-portfolio");
  await root.locator('[data-testid="guardian-data-status"]').waitFor();

  // Hard limits: max 6 KPI tiles, 1 tab strip (4 sections), collapsed Broker Snapshot
  assert.equal(await root.locator(".ws-metric").count(), 6, "max 6 KPI tiles on Overview");
  assert.equal(await root.locator(".ws-tabs a").count(), 4, "4 sections");
  assert.equal(await root.locator("#pf-broker-details").evaluate((d) => d.open), false, "Broker snapshot collapsed");
  assertNoOverflow(page);

  // Single shared Paper Order Ticket drawer
  await root.locator('[data-testid="open-paper-ticket"]').click();
  await page.locator("#paper-order-drawer[open]").waitFor();
  assert.equal(await page.locator('[data-testid="paper-order-ticket"]').count(), 1, "exactly 1 shared paper order ticket");
  assert.equal(await page.locator("#pt-submit").isDisabled(), true, "manual confirm checkbox gates submit");
  await page.keyboard.press("Escape");

  // Positions & Orders segmented switch (1 visible table)
  await page.evaluate(() => { location.hash = "#portfolio/positions"; });
  await root.locator('[data-testid="seg-positions"]').waitFor();
  for (const s of ["pending", "fills", "rejected", "positions"]) {
    await root.locator(`[data-testid="seg-${s}"]`).click();
    assert.equal(await root.locator(`[data-testid="seg-${s}"]`).getAttribute("aria-pressed"), "true");
  }
  assert.ok((await root.locator("table").count()) <= 1, "max 1 visible table in Positions & Orders");
  assert.equal(await root.locator("#pf-rotation-details").evaluate((d) => d.open), false, "Rotation collapsed");

  // Paper Trading & Performance (simulation separated from paper fills)
  await page.evaluate(() => { location.hash = "#portfolio/trading"; });
  await root.getByText("PERMANENTLY LOCKED").waitFor();
  await page.evaluate(() => { location.hash = "#portfolio/performance"; });
  await root.getByText("Realized Paper Equity Curve").waitFor();
  assert.equal(await root.locator(".pf-details").count(), 2, "max 2 collapsibles in Performance");

  await page.setViewportSize(VIEWPORTS["1920x1080"]);
  await assertNoOverflow(page);
  await page.setViewportSize(VIEWPORTS["390x844"]);
  await assertNoOverflow(page);

  assert.deepEqual(log.errors.filter((e) => !/Failed to load resource/.test(e)), [], "console errors");
  console.log("portfolio OK");
} finally {
  await browser?.close();
  await stopServer();
}
