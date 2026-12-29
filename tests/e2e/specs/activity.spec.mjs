// Phase 5 verification: Unified ACTIVITY & AUDIT workspace (7 filters, Timeline as sort option, Holds & Blocks, Audit attestation).
import assert from "node:assert/strict";
import { chromium } from "playwright";
import { startServer, stopServer } from "../lib/server.mjs";
import { collectConsole, assertNoOverflow, VIEWPORTS } from "../lib/checks.mjs";

let browser;
try {
  const url = await startServer({ port: 8853 });
  browser = await chromium.launch({ channel: "msedge" });
  const page = await browser.newPage({ viewport: VIEWPORTS["1366x768"] });
  page.setDefaultTimeout(10000);
  const log = collectConsole(page);

  await page.goto(url + "/#activity");
  const root = page.locator("#ws-activity");
  await root.locator('[data-testid="act-filter-decisions"]').waitFor();
  // Exactly 8 filter chips (incl. Learning) + Timeline is a sort option (NOT a tab)
  assert.equal(await root.locator(".act-chip").count(), 8, "8 activity filters");
  assert.equal(await root.locator(".ws-tabs").count(), 0, "no nested tab strip");
  assert.equal(await root.locator("#act-sort option[value='timeline']").count(), 1, "timeline is a sort option");

  for (const id of ["alerts", "news-risks", "trades", "sessions", "audit", "holds-blocks", "learning", "decisions"]) {
    await root.locator(`[data-testid="act-filter-${id}"]`).click();
    await page.waitForTimeout(180);
    await assertNoOverflow(page);
  }

  // Audit has Public Reference Attestation form
  await root.locator('[data-testid="act-filter-audit"]').click();
  await root.locator("#act-attestation > summary").click();
  assert.ok(await root.locator("#att-url").isVisible(), "attestation form visible inside Audit");

  // Holds & Blocks shows news risks, compliance holds form, and gate blocks
  await root.locator('[data-testid="act-filter-holds-blocks"]').click();
  await root.locator("#act-hold-issuer").waitFor();
  await root.getByRole("heading", { name: /Investor Gate Blocks/i }).waitFor();

  await page.setViewportSize(VIEWPORTS["1920x1080"]);
  await assertNoOverflow(page);
  await page.setViewportSize(VIEWPORTS["390x844"]);
  await assertNoOverflow(page);

  assert.deepEqual(log.errors.filter((e) => !/Failed to load resource/.test(e)), [], "console errors");
  console.log("activity OK");
} finally {
  await browser?.close();
  await stopServer();
}
