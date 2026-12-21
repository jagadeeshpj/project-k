import assert from "node:assert/strict";
import { chromium } from "playwright";
import { startServer, stopServer } from "../lib/server.mjs";
import { collectConsole, assertNoOverflow, shot, VIEWPORTS } from "../lib/checks.mjs";

const NAV = [
  ["home", ["home"]],
  ["discover", ["discover", "radar"]],
  ["ai-research", ["ai-research", "research-terminal"]],
  ["portfolio", ["portfolio", "guardian"]],
  ["activity", ["activity", "decisions"]],
];
let browser;
try {
  const url = await startServer({ port: 8771 });
  browser = await chromium.launch({ channel: "msedge" });
  const page = await browser.newPage({ viewport: VIEWPORTS["1366x768"] });
  const log = collectConsole(page);
  const workspace = () => page.evaluate(() => document.documentElement.dataset.nexusWorkspace);
  const go = async (hash) => { await page.evaluate((h) => { location.hash = h; }, hash); await page.waitForTimeout(150); };

  // Empty hash lands on Home.
  await page.goto(url + "/");
  await page.waitForFunction(() => document.documentElement.dataset.nexusWorkspace);
  assert.equal(await workspace(), "home", "empty hash -> home");
  assert.equal(new URL(await page.locator("a.brand").evaluate((a) => a.href)).hash, "#home", "brand links to #home");

  // Exactly five primary workspaces in sidebar; Settings is separate icon in header; zero classic nav.
  assert.equal(await page.locator("#rail .rail-primary a").count(), 5, "exactly 5 primary nav items");
  assert.equal(await page.locator(".rail-classic").count(), 0, "no duplicate classic nav");
  assert.ok(await page.locator("#header-settings").isVisible(), "separate Settings icon visible");
  assert.ok(await page.locator('[data-testid="real-broker-locked"]').isVisible(), "real broker locked badge visible");

  // Five primary routes via real nav clicks + Settings icon.
  for (const [id, expected] of NAV) {
    await page.locator(`#rail .rail-primary a[href="#${id}"]`).click();
    await page.waitForFunction((exp) => exp.includes(document.documentElement.dataset.nexusWorkspace), expected);
    assert.equal(await page.locator(`#rail .rail-primary a[href="#${id}"]`).getAttribute("aria-current"), "page", `${id} active state`);
    if (id === "home") assert.ok(await page.locator("#ws-home").isVisible(), "#ws-home visible");
    else assert.notEqual(await page.locator("#page-title").innerText(), "Workspace unavailable", id);
  }
  await page.locator("#header-settings").click();
  await page.waitForFunction(() => document.documentElement.dataset.nexusWorkspace === "settings");
  assert.equal(await page.locator("#header-settings").getAttribute("aria-current"), "page", "settings active state");

  // Legacy and unknown hashes.
  await go("#overview");
  assert.equal(await workspace(), "overview", "legacy #overview");
  await go("#research");
  assert.equal(await workspace(), "portfolio", "legacy #research -> backtest");
  await go("#no-such-view");
  assert.equal(await workspace(), "home", "unknown -> home");
  assert.equal(new URL(page.url()).hash, "#home");
  assert.match(await page.locator("#toast").innerText(), /Unknown view/);

  // Ask NEXUS event.
  await page.evaluate(() => { window.__buddy = 0; window.addEventListener("nexus:buddy-open", () => window.__buddy++); });
  await page.locator("#ask-nexus").click();
  assert.equal(await page.evaluate(() => window.__buddy), 1, "nexus:buddy-open dispatched");

  // Ctrl+K search: workspace list, workspace jump, stock pick.
  const row = { symbol: "NSE_EQ|INE002A01018", trading_symbol: "RELIANCE", exchange: "NSE", name: "Reliance Industries", instrument_type: "EQ", isin: "INE002A01018" };
  await page.route("**/api/research/instruments*", (r) => r.fulfill({ json: { rows: [row], total: 1 } }));
  await page.keyboard.press("Control+k");
  assert.ok(await page.locator("#palette").evaluate((d) => d.open), "Ctrl+K opens search");
  assert.equal(await page.locator("#palette-workspaces").evaluate((e) => e.previousElementSibling.textContent), "Go to workspace");
  await page.locator("#palette-search").fill("discover");
  await page.locator("#palette-workspaces a", { hasText: "Discover" }).click();
  await page.waitForFunction(() => document.documentElement.dataset.nexusWorkspace === "discover");
  await page.evaluate(() => { window.__picked = null; window.addEventListener("nexus:instrument-picked", (e) => { window.__picked = e.detail; }); });
  await page.keyboard.press("Control+k");
  await page.locator("#palette-search").fill("reliance");
  const stock = page.locator("#palette-instruments a.palette-choice").first();
  await stock.waitFor();
  await stock.click();
  await page.waitForFunction(() => document.documentElement.dataset.nexusWorkspace === "ai-research");
  assert.equal(await page.evaluate(() => window.__picked?.target), "terminal", "instrument-picked dispatched");

  // Skip link: first Tab stop, moves focus to the workspace.
  await page.reload();
  await page.keyboard.press("Tab");
  assert.equal(await page.evaluate(() => document.activeElement.className), "skip-workspace", "skip link is first tab stop");
  await page.keyboard.press("Enter");
  assert.equal(await page.evaluate(() => document.activeElement.id), "workspace-content", "skip link focuses workspace");

  // Persistent safety controls and overflow at three widths.
  for (const key of ["1366x768", "1920x1080", "390x844"]) {
    await page.setViewportSize(VIEWPORTS[key]);
    await go("#home");
    for (const sel of ["#emergency", ".paper-chip", '[data-testid="real-broker-locked"]', "#ask-nexus", "#search-open", "a.brand", "#header-settings"]) {
      assert.ok(await page.locator(sel).isVisible(), `${sel} visible at ${key}`);
      const box = await page.locator(sel).boundingBox();
      assert.ok(box.x >= 0 && box.x + box.width <= VIEWPORTS[key].width + 0.5, `${sel} inside viewport at ${key}`);
    }
    await assertNoOverflow(page);
    await shot(page, "accel", "l1", "shell", key);
  }
  // Rail collapses to icons below 1280px, full labels above.
  await page.setViewportSize({ width: 1100, height: 700 });
  assert.ok(!(await page.locator("#rail .rail-primary .lbl").first().isVisible()), "icon rail at 1100");
  assert.ok(await page.locator('#rail .rail-primary a[href="#discover"]').isVisible());
  await page.setViewportSize(VIEWPORTS["1366x768"]);
  assert.ok(await page.locator("#rail .rail-primary .lbl").first().isVisible(), "labels at 1366");

  // Mobile drawer.
  await page.setViewportSize(VIEWPORTS["390x844"]);
  assert.ok(!(await page.locator("#rail").isVisible()), "drawer closed at 390");
  await page.locator("#rail-toggle").click();
  assert.ok(await page.locator("#rail").isVisible(), "drawer opens");
  await page.locator('#rail a[href="#portfolio"]').click();
  await page.waitForFunction(() => document.documentElement.dataset.nexusWorkspace === "portfolio");
  assert.ok(!(await page.locator("#rail").isVisible()), "drawer closes after navigation");

  assert.deepEqual(log.errors, [], "console errors");
  console.log("l1-shell OK, warnings:", log.warnings.length);
} finally {
  await browser?.close();
  await stopServer();
}
