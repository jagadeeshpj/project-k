import assert from "node:assert/strict";
import { chromium } from "playwright";
import { startServer, stopServer } from "../lib/server.mjs";
import { collectConsole, assertNoOverflow, shot, VIEWPORTS } from "../lib/checks.mjs";

let browser;
try {
  const url = await startServer({ port: 8779 });
  browser = await chromium.launch({ channel: "msedge" });
  const page = await browser.newPage({ viewport: VIEWPORTS["1366x768"] });
  const log = collectConsole(page);
  await page.addLocatorHandler(page.locator("#confirm[open]"), (d) => d.locator("button[value=confirm]").click()); // in-page "Discard unsaved settings?" guard
  // Real fixture DB has no fills (investor gate blocks seeding): the honest empty state must show.
  // The Performance Lab was absorbed into Portfolio > Performance (#lab redirects to #ws-portfolio Overview; #lab/<sub> maps to Performance).
  await page.goto(url + "/#lab");
  await page.locator("#ws-portfolio").waitFor({ state: "visible" });
  await page.goto(url + "/#portfolio/performance");
  await page.locator("#ws-portfolio").getByText("Not enough data").first().waitFor();
  // Rendering check only: stub the two read endpoints with synthetic closed fills (test data, not app data).
  const fill = (d, n) => ({ record_type: "FILL", date: d, symbol: "TEST", side: "SELL", net_pnl_paise: n, outcome: n > 0 ? "WIN" : "LOSS", setup_score: 60, trade_reason: "stub" });
  await page.route("**/api/portfolio/journal/export*", (r) => r.fulfill({ json: [fill("2026-12-01", 500), fill("2026-12-02", -800), fill("2026-12-03", 300)] }));
  await page.route("**/api/portfolio/performance-mirror*", (r) => r.fulfill({ json: { summary: { win_rate_pct: 66.7, profit_factor: 1.2 } } }));
  await page.reload();
  await page.locator("#ws-portfolio .ws-metric").first().waitFor();
  assert.ok((await page.locator("#ws-portfolio .ws-metric").count()) >= 5, "performance metrics rendered");
  assert.ok(await page.locator("#ws-portfolio .pf-curve polyline").count(), "equity curve drawn from fills");
  await page.locator("#ws-portfolio .pf-range button", { hasText: "1Y" }).click();
  await page.locator("#ws-portfolio .pf-range button[aria-pressed=true]", { hasText: "1Y" }).waitFor();

  // Legacy #lab/<sub> routes now land on Portfolio > Performance; the simulation panels are collapsed <details> there.
  for (const [sub, probe, summary] of [["outcomes", "Realized Paper Equity Curve"], ["backtest", "SIMULATION", "Walk-Forward"], ["stress", "Run stress test", "Stress Test"], ["sessions", "Realized Paper Equity Curve"]]) {
    await page.goto(`${url}/#lab/${sub}`);
    await page.locator("#ws-portfolio").getByText("Realized Paper Equity Curve").first().waitFor();
    if (summary) await page.locator("#ws-portfolio .pf-details > summary", { hasText: summary }).click();
    await page.locator("#ws-portfolio").getByText(probe).first().waitFor();
    for (const size of ["1366x768", "1920x1080"]) {
      await page.setViewportSize(VIEWPORTS[size]);
      await assertNoOverflow(page);
    }
    await page.setViewportSize(VIEWPORTS["1366x768"]);
  }
  await page.goto(`${url}/#lab/stress`);
  await page.locator("#ws-portfolio .pf-details > summary", { hasText: "Stress Test" }).click();
  await page.locator("#ws-portfolio form button[type=submit]").click();
  await page.locator("#ws-portfolio .pf-note", { hasText: "Stressed:" }).first().waitFor();
  await shot(page, "accel", "l9", "lab-stress", "1366x768");
  await page.goto(`${url}/#portfolio/performance`);
  await page.locator("#ws-portfolio .ws-metric").first().waitFor();
  await shot(page, "accel", "l9", "lab-performance", "1366x768");
  await page.setViewportSize(VIEWPORTS["1920x1080"]);
  await shot(page, "accel", "l9", "lab-performance", "1920x1080");
  await page.setViewportSize(VIEWPORTS["1366x768"]);

  // Settings: sticky save bar + dirty badge, ids intact, no overflow.
  await page.goto(`${url}/#settings`);
  await page.locator("#settings-fields .setting-group").first().waitFor();
  for (const id of ["settings-form", "settings-search", "apply-settings", "restore-defaults", "settings-export"]) assert.ok(await page.locator("#" + id).count(), id);
  assert.equal(await page.locator(".settings-dirty").innerText(), "", "clean at load");
  const field = page.locator("#settings-fields input[type=number]").first();
  await field.fill(String((Number(await field.inputValue()) || 0) + 1));
  await page.locator(".settings-dirty", { hasText: "Unsaved changes" }).waitFor();
  assert.equal(await page.locator("#settings-form .settings-actions").evaluate((e) => getComputedStyle(e).position), "sticky");
  for (const size of ["1366x768", "1920x1080"]) { await page.setViewportSize(VIEWPORTS[size]); await assertNoOverflow(page); }
  await shot(page, "accel", "l9", "settings", "1920x1080");
  for (const route of ["upstox", "providers", "engine", "intelligence-settings", "risk", "notifications", "system", "recovery"]) {
    await page.goto(`${url}/#${route}`);
    await page.locator(`[data-views~="${route}"]`).first().waitFor({ state: "visible" });
    await assertNoOverflow(page);
  }
  assert.deepEqual(log.errors, [], "console errors");
  console.log("l9 lab OK");
} finally {
  await browser?.close();
  await stopServer();
}
