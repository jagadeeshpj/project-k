import assert from "node:assert/strict";
import { chromium } from "playwright";
import { startServer, stopServer } from "../lib/server.mjs";
import { collectConsole, assertNoOverflow, shot, VIEWPORTS } from "../lib/checks.mjs";
import { runAxe, assertNoAxeViolations } from "../lib/a11y.mjs";

// The redesigned shell: 5 primary rail workspaces + Settings via the header gear (overview/terminal/ai-center/research-studio were retired from the rail).
const WORKSPACES = ["home", "discover", "ai-research", "portfolio", "activity", "settings"];
const sizes = ["1366x768", "1920x1080"];
let browser;
try {
  const url = await startServer({ port: 8775 });
  browser = await chromium.launch({ channel: "msedge" });
  const dash = await (await fetch(url + "/api/dashboard")).json();
  assert.equal(dash.quote_source, "SIMULATED", "server must run in fixture mode");
  const page = await browser.newPage({ viewport: VIEWPORTS["1366x768"] });
  const log = collectConsole(page);
  await page.goto(url + "/");
  await page.locator("#connection").filter({ hasText: "Backend stream connected" }).waitFor();
  for (const name of WORKSPACES) {
    const link = name === "settings" ? page.locator("#header-settings") : page.locator(`#rail nav a[href="#${name}"]`);
    if (!(await link.isVisible())) await page.locator("#rail-toggle").click();
    await link.click();
    await page.waitForFunction((n) => window.NexusStore?.getWorkspace() === n, name);
    for (const size of sizes) {
      await page.setViewportSize(VIEWPORTS[size]);
      await assertNoOverflow(page);
    }
    await page.setViewportSize(VIEWPORTS["1366x768"]);
    const axe = await runAxe(page);
    console.log(`${name}: axe ${axe.skipped ? axe.message : axe.violations.length + " violations"}`);
    assertNoAxeViolations(axe);
    await shot(page, "a1", "a1-5", name, "1366x768");
  }
  assert.deepEqual(log.errors, [], "console errors");
  assert.deepEqual(log.failedRequests, [], "failed requests");
  console.log(`console warnings: ${log.warnings.length}, failed requests: ${log.failedRequests.length}`);
  console.log("a1-5 smoke OK");
} finally {
  await browser?.close();
  await stopServer();
}
