import assert from "node:assert/strict";
import { chromium } from "playwright";
import { startServer, stopServer } from "../lib/server.mjs";
import { assertNoOverflow, VIEWPORTS } from "../lib/checks.mjs";

let browser;
try {
  const url = await startServer({ port: Number(process.env.E2E_PORT || 8911) });
  browser = await chromium.launch({ channel: "msedge" });
  const page = await browser.newPage({ viewport: VIEWPORTS["1366x768"] });
  await page.goto(url + "/#mission");
  await page.locator('[href="#settings"]').first().click().catch(() => page.evaluate(() => { location.hash = "#settings"; }));
  const panel = page.locator(".perf-sources");
  await panel.waitFor();
  assert.equal(await panel.locator("details").evaluate((d) => d.open), false, "collapsed by default");
  await page.evaluate(() => window.__nexusPerfFlush());  // push the route timing now instead of waiting 5s
  await page.waitForResponse((r) => r.url().endsWith("/api/perf/client") && r.status() === 200);
  await panel.locator("summary").click();
  await panel.locator(".perf-table").waitFor();
  const names = await panel.locator(".perf-table tbody th").allInnerTexts();
  assert.ok(names.some((n) => n.startsWith("route#")), `client route timing listed: ${names}`);
  assert.ok(names.includes("/api/health") || names.some((n) => n.startsWith("/api/")), "http timings listed by route template");
  const summary = await (await page.request.get(url + "/api/perf/summary?minutes=5")).json();
  assert.ok(summary.rows.some((r) => r.kind === "client"), "backend recorded the client timing");
  await assertNoOverflow(page);

  // Toggle off: the panel says so and stops recording.
  const off = page.waitForResponse((r) => r.url().endsWith("/api/perf/settings") && r.request().method() === "PUT");
  await panel.getByLabel(/Write performance log/).uncheck();
  assert.equal((await off).status(), 200);
  await panel.locator(".perf-table").waitFor();  // earlier rows stay visible, reloaded from the backend
  assert.equal(await panel.getByLabel(/Write performance log/).isChecked(), false);
  assert.equal((await (await page.request.get(url + "/api/perf/summary")).json()).enabled, false);
  console.log("perf-panel OK");
} finally {
  await browser?.close();
  await stopServer();
}
