import assert from "node:assert/strict";
import { chromium } from "playwright";
import { startServer, stopServer } from "../lib/server.mjs";
import { collectConsole, assertNoOverflow, VIEWPORTS } from "../lib/checks.mjs";

let browser;
try {
  const url = await startServer({ port: 8842 });
  browser = await chromium.launch({ channel: "msedge" });
  const page = await browser.newPage({ viewport: VIEWPORTS["1366x768"] });
  const log = collectConsole(page);
  await page.goto(url + "/#settings");
  const rows = page.locator(".strategy-book .strat-row[data-strategy]");
  await rows.first().waitFor();
  assert.equal(await rows.count(), 5, "one row per horizon");
  assert.equal(await page.locator('.strategy-book [name="authorized"]:checked').count(), 0, "every strategy defaults OFF");
  for (const size of ["1366x768", "1920x1080"]) { await page.setViewportSize(VIEWPORTS[size]); await assertNoOverflow(page); }

  // Authorize swing and save: the backend's stored value comes back.
  const swing = page.locator('.strategy-book [data-strategy="swing"]');
  await swing.locator('[name="authorized"]').check();
  await swing.locator("summary").click(); // limits are collapsed by default
  await swing.locator('[name="capital_rupees"]').fill("2000");
  const saved = page.waitForResponse((r) => r.url().endsWith("/api/strategies") && r.request().method() === "PUT");
  await page.getByRole("button", { name: "Save strategies" }).click();
  assert.equal((await saved).status(), 200);
  await page.locator('.strategy-book [data-strategy="swing"]').getByText("AUTHORIZED").waitFor();
  const stored = await (await page.request.get(url + "/api/strategies")).json();
  assert.equal(stored.strategies.swing.authorized, true);
  assert.equal(stored.strategies.swing.capital_rupees, 2000);
  assert.equal(stored.strategies.intraday.authorized, false);

  // An out-of-range risk is refused by the backend and its reason is shown.
  await page.locator('.strategy-book [data-strategy="intraday"] summary').click();
  await page.locator('.strategy-book [data-strategy="intraday"] [name="max_trade_risk_rupees"]').fill("9999");
  await page.getByRole("button", { name: "Save strategies" }).click();
  await page.locator(".strategy-book .strat-msg").filter({ hasText: /less than or equal|250/ }).waitFor();
  assert.deepEqual(log.errors?.filter?.((e) => !/422|Failed to load resource/.test(String(e))) ?? [], [], "no console errors");
  console.log("strategy-settings OK");
} finally {
  await browser?.close();
  await stopServer();
}
