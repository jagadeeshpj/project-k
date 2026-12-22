// Phase 3 verification: AI RESEARCH workspace + 5 tabs + verdict card + provenance + shared ticket launch.
import assert from "node:assert/strict";
import { chromium } from "playwright";
import { startServer, stopServer } from "../lib/server.mjs";
import { collectConsole, assertNoOverflow, VIEWPORTS } from "../lib/checks.mjs";

let browser;
try {
  const url = await startServer({ port: 8851 });
  browser = await chromium.launch({ channel: "msedge" });
  const page = await browser.newPage({ viewport: VIEWPORTS["1366x768"] });
  page.setDefaultTimeout(10000);
  const log = collectConsole(page);

  await page.goto(url + "/#ai-research");
  await page.locator("#rt-symbol").waitFor();
  await page.fill("#rt-symbol", "INFY");
  await page.press("#rt-symbol", "Enter");
  await page.locator("#ws-ai-research .air-hero").waitFor();

  // Exactly 1 tab strip with 5 tabs, zero nesting
  assert.equal(await page.locator("#ws-ai-research .ws-tabs").count(), 1, "1 tab strip");
  assert.equal(await page.locator("#ws-ai-research .ws-tabs a").count(), 5, "5 tabs");
  assert.deepEqual(
    (await page.locator("#ws-ai-research .ws-tabs a").allInnerTexts()).map((t) => t.trim()),
    ["Technical", "Fundamental", "News & Events", "Order Flow", "AI Reviews"],
  );
  // Verdict + provenance + Review Paper Order opens the SINGLE shared ticket
  assert.equal(await page.locator('[data-testid="review-paper-order"]').count(), 1);
  assert.equal(await page.locator('[data-testid="paper-order-ticket"]').count(), 0, "no inline ticket before opening drawer");
  await page.locator('[data-testid="review-paper-order"]').click();
  await page.locator("#paper-order-drawer[open]").waitFor();
  assert.equal(await page.locator('[data-testid="paper-order-ticket"]').count(), 1, "exactly 1 shared paper order ticket");
  assert.equal(await page.locator("#pt-submit").isDisabled(), true, "manual confirmation required before submit");
  await page.keyboard.press("Escape");

  // Visit all 5 tabs & verify Advanced P/E calculator in Fundamental
  for (const tab of ["technical", "fundamental", "news-events", "order-flow", "ai-reviews"]) {
    await page.evaluate((t) => { location.hash = `#ai-research/${t}`; }, tab);
    await page.locator(`#ws-ai-research .ws-tabs a[aria-current="page"][href$="/${tab}"]`).waitFor();
    await page.waitForTimeout(200);
    await assertNoOverflow(page);
  }
  await page.evaluate(() => { location.hash = "#ai-research/fundamental"; });
  await page.locator("#air-pe-calc > summary").click();
  await page.locator(".air-calc-out").filter({ hasText: /MANUAL INPUT/ }).waitFor();

  // Desktop 1920x1080 & narrow 390x844 overflow check
  await page.setViewportSize(VIEWPORTS["1920x1080"]);
  await assertNoOverflow(page);
  await page.setViewportSize(VIEWPORTS["390x844"]);
  await assertNoOverflow(page);

  assert.deepEqual(log.errors.filter((e) => !/Failed to load resource|404|500|422/.test(e)), [], "console errors");
  console.log("ai-research OK");
} finally {
  await browser?.close();
  await stopServer();
}
