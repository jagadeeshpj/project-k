import assert from "node:assert/strict";
import { chromium } from "playwright";
import { startServer, stopServer } from "../lib/server.mjs";
import { collectConsole, assertNoOverflow, shot, ALL_VIEWPORTS } from "../lib/checks.mjs";

let browser;
try {
  const url = await startServer({ port: 8778 });
  browser = await chromium.launch({ channel: "msedge" });
  const page = await browser.newPage({ viewport: ALL_VIEWPORTS["1366x768"] });
  const log = collectConsole(page);
  await page.goto(url + "/#terminal");
  await page.locator("#connection").filter({ hasText: "Backend stream connected" }).waitFor();
  await page.waitForFunction(() => window.NexusStore?.getWorkspace() === "terminal");
  await page.locator("#watch-rows tr").first().waitFor();
  assert.ok(await page.locator("#chart canvas").count() > 0, "chart canvas rendered");
  assert.match(await page.locator(".ticket-paper").innerText(), /PAPER/);
  // Selection syncs and shows selected state.
  const second = page.locator("#watch-rows tr").nth(1);
  const sym = (await second.locator(".symbol-button").innerText()).trim();
  await second.locator(".symbol-button").click();
  await page.locator("#watch-rows tr.selected[aria-current='true']").waitFor();
  assert.ok((await page.locator("#ticket-symbol").innerText()).length > 0, "ticket symbol set: " + sym);
  for (const key of ["1366x768", "1920x1080", "2560x1440", "390x844"]) {
    await page.setViewportSize(ALL_VIEWPORTS[key]);
    await assertNoOverflow(page);
    const box = await page.locator("#emergency").boundingBox();
    const stop = await page.locator("#emergency").isVisible();
    if (key !== "390x844") assert.ok(stop && box.y >= 0 && box.y + box.height <= ALL_VIEWPORTS[key].height, `emergency visible at ${key}`);
    await shot(page, "accel", "l8", "terminal", key);
  }
  await page.setViewportSize(ALL_VIEWPORTS["1366x768"]);
  // Emergency stays in view after scrolling the workspace.
  await page.locator("main").evaluate((m) => { m.scrollTop = m.scrollHeight; });
  assert.ok(await page.locator("#emergency").isVisible());
  const box = await page.locator("#emergency").boundingBox();
  assert.ok(box.y >= 0 && box.y < 100, "emergency pinned at top after scroll");
  // A manual BUY with no investor verdict is refused by the backend; the ticket must show that exact reason (no bypass, no generic text).
  await page.locator("#side").selectOption("BUY");
  const refused = page.waitForResponse((r) => r.url().endsWith("/api/orders") && r.request().method() === "POST");
  await page.locator("#submit-order").click();
  await page.locator("dialog[open] button", { hasText: "Confirm" }).click();
  const refusal = await refused;
  assert.equal(refusal.status(), 422, "unverified BUY refused by the backend");
  const reason = (await refusal.json()).detail;
  assert.match(reason, /Investor gate/);
  await page.locator("#ticket-message[data-kind='blocked']").waitFor();
  assert.equal((await page.locator("#ticket-message").innerText()).trim(), reason, "ticket shows the backend gate reason verbatim");
  // market-board.js (not L8) calls external-backed quote/financials; the harness network guard answers 500 by design.
  const guarded = /\/api\/(research\/instruments\/[^/]+\/quote|investment\/financials\/|orders$)/;
  assert.ok(log.failedRequests.every((r) => guarded.test(r)), "unexpected failed requests: " + log.failedRequests.join(" ; "));
  assert.deepEqual(log.errors.filter((e) => !/Failed to load resource/.test(e)), [], "console errors");
  console.log("l8-terminal OK");
} finally {
  await browser?.close();
  await stopServer();
}
