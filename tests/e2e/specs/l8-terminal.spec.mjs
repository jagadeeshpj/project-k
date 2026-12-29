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
  const baseSym = sym.split(/\s*·\s*/)[0];
  await second.locator(".symbol-button").click();
  await page.locator("#watch-rows tr.selected[aria-current='true']").waitFor();
  // Selection syncs into the single shared Paper Order Ticket drawer (replaces the retired inline terminal ticket).
  await page.locator(".ticket-panel button", { hasText: "Open Paper Order Ticket" }).click();
  await page.locator("#paper-order-drawer[open]").waitFor();
  assert.equal((await page.locator("#pt-symbol").inputValue()).trim(), baseSym, "ticket symbol set: " + sym);
  await page.keyboard.press("Escape");
  await page.locator("#paper-order-drawer[open]").waitFor({ state: "hidden" });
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
  // A manual BUY with no investor verdict is refused by the backend; the shared ticket must show that exact reason (no bypass, no generic text).
  await page.locator(".ticket-panel button", { hasText: "Open Paper Order Ticket" }).click();
  await page.locator("#paper-order-drawer[open]").waitFor();
  await page.locator("#pt-side").selectOption("BUY");
  assert.equal(await page.locator("#pt-submit").isDisabled(), true, "manual confirm checkbox gates submit");
  await page.locator("#pt-manual-confirm").check();
  const refused = page.waitForResponse((r) => r.url().endsWith("/api/paper-orders") && r.request().method() === "POST");
  await page.locator("#pt-submit").click();
  const refusal = await refused;
  assert.equal(refusal.status(), 422, "unverified BUY refused by the backend");
  const reason = (await refusal.json()).detail;
  assert.match(reason, /Investor gate/);
  await page.locator('[data-testid="paper-ticket-output"].refused').waitFor();
  assert.equal((await page.locator('[data-testid="paper-ticket-output"]').innerText()).trim(), reason, "ticket shows the backend gate reason verbatim");
  // market-board.js (not L8) calls external-backed quote/financials; the harness network guard answers 500 by design.
  const guarded = /\/api\/(research\/instruments\/[^/]+\/quote|investment\/financials\/|(paper-)?orders$)/;
  assert.ok(log.failedRequests.every((r) => guarded.test(r)), "unexpected failed requests: " + log.failedRequests.join(" ; "));
  assert.deepEqual(log.errors.filter((e) => !/Failed to load resource/.test(e)), [], "console errors");
  console.log("l8-terminal OK");
} finally {
  await browser?.close();
  await stopServer();
}
