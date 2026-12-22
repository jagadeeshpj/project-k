// Phase 2 Step 1 verification: Home workspace + Global Header + 5-workspace nav + persistence + banners + routes.
// Strictly read-only: never places or submits any paper order.
import assert from "node:assert/strict";
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { chromium } from "playwright";
import { startServer, stopServer, removeDir } from "../lib/server.mjs";
import { collectConsole, assertNoOverflow, VIEWPORTS } from "../lib/checks.mjs";

const dir = mkdtempSync(join(tmpdir(), "nexus-step1-"));
const db = join(dir, "step1.db");
const PORT = 8792;
let browser;

try {
  let url = await startServer({ port: PORT, db });
  browser = await chromium.launch({ channel: "msedge" });
  const context = await browser.newContext({ viewport: VIEWPORTS["1366x768"] });
  const page = await context.newPage();
  const log = collectConsole(page);

  // 1 & 2 & 3: Home & Global Header render, exactly 5 primary nav items, Settings icon separate.
  await page.goto(url + "/");
  await page.waitForFunction(() => document.documentElement.dataset.nexusWorkspace === "home");
  await page.locator("#ws-home .ws-metric").first().waitFor();
  assert.equal(await page.locator("#rail .rail-primary a").count(), 5, "5 primary nav links");
  assert.equal(await page.locator(".rail-classic").count(), 0, "no classic duplicate nav");
  assert.equal(await page.locator(".index-strip").count(), 0, "no duplicate top index-strip");
  assert.equal(await page.locator("#ws-home .ws-metric").count(), 6, "max 6 KPI tiles on Home");
  assert.equal(await page.locator("#ws-home #home-system-details").evaluate((d) => d.open), false, "System Details collapsed");
  assert.equal(await page.locator("#exchange-switch").count(), 1, "single exchange selector in DOM");

  // Single-line 5-stage pipeline
  const stages = await page.locator("#ws-home .home-pipeline .pipe-stage span").allInnerTexts();
  assert.deepEqual(stages.map((s) => s.toUpperCase()), ["UNIVERSE", "ELIGIBLE", "RESEARCHED", "QUALIFIED", "BLOCKED"]);

  // Global header mandatory items
  for (const sel of ["a.brand", "#search-open", "#ask-nexus", "#top-session", "#header-source", "#exchange-switch", ".paper-chip", '[data-testid="real-broker-locked"]', "#emergency", "#header-settings"]) {
    assert.ok(await page.locator(sel).isVisible(), `${sel} visible in global header`);
  }
  assert.equal((await page.locator(".paper-chip").innerText()).trim(), "PAPER MODE");
  assert.match(await page.locator('[data-testid="real-broker-locked"]').getAttribute("aria-label"), /Real broker orders locked/i);
  assert.ok(await page.locator("#home-open-monitor").isVisible(), "Compact monitor button visible on Home");
  assert.equal(await page.locator("#home-open-monitor").getAttribute("href"), "/?compact=1#monitor", "Compact monitor href");
  assertNoOverflow(page);

  // 4 & 5: Exchange selector updates state & persists across reload AND backend restart (DB + localStorage).
  await page.locator('#exchange-switch button[data-exchange="NSE"]').click();
  await page.waitForFunction(() => document.querySelector('#exchange-switch button[data-exchange="NSE"]')?.getAttribute("aria-pressed") === "true");
  assert.equal(await page.evaluate(() => localStorage.getItem("nexus.exchange")), "NSE");
  await page.reload();
  await page.waitForFunction(() => document.documentElement.dataset.nexusWorkspace === "home");
  assert.equal(await page.locator('#exchange-switch button[data-exchange="NSE"]').getAttribute("aria-pressed"), "true", "NSE persists after reload");

  // Restart isolated server on same DB and check persisted exchange_focus + terminal_preferences
  await stopServer();
  url = await startServer({ port: PORT, db });
  await page.goto(url + "/#home");
  await page.waitForFunction(() => document.documentElement.dataset.nexusWorkspace === "home");
  assert.equal(await page.locator('#exchange-switch button[data-exchange="NSE"]').getAttribute("aria-pressed"), "true", "NSE persists across restart");
  // Restore BOTH for clean subsequent checks
  await page.locator('#exchange-switch button[data-exchange="BOTH"]').click();
  await page.waitForFunction(() => document.querySelector('#exchange-switch button[data-exchange="BOTH"]')?.getAttribute("aria-pressed") === "true");

  // 6: Ctrl+K global search works
  await page.keyboard.press("Control+k");
  assert.ok(await page.locator("#palette").evaluate((d) => d.open), "Ctrl+K opens palette");
  await page.locator("#palette-search").fill("discover");
  await page.locator("#palette-workspaces a", { hasText: "Discover" }).click();
  await page.waitForFunction(() => document.documentElement.dataset.nexusWorkspace === "discover");

  // G+H chord back to Home; ? shortcut help
  await page.keyboard.press("g");
  await page.keyboard.press("h");
  await page.waitForFunction(() => document.documentElement.dataset.nexusWorkspace === "home");
  await page.keyboard.press("?");
  assert.ok(await page.locator("#shortcut-help").evaluate((d) => d.open), "? opens shortcut help");
  assert.match(await page.locator("#shortcut-help").innerText(), /Home[\s\S]*G then H/);
  await page.keyboard.press("Escape");

  // 7: Alt+B opens Buddy drawer with current symbol context & history selector
  await page.evaluate(() => window.NexusStore.set("symbol", "INFY"));
  await page.keyboard.press("Alt+b");
  await page.locator("#buddy-drawer.open").waitFor();
  assert.equal(await page.locator("#bd-symbol").inputValue(), "INFY", "Buddy inherits current symbol");
  assert.equal(await page.locator("#bd-history").count(), 1, "Buddy history bar present");
  await page.keyboard.press("Escape");

  // 8: Emergency stop toggles safely (never places orders)
  await page.locator("#emergency:not([disabled])").waitFor();
  await page.locator("#emergency").click();
  await page.locator("#confirm[open]").waitFor().catch(() => {});
  if (await page.locator("#confirm").evaluate((d) => d.open)) {
    await page.locator('#confirm button[value="confirm"]').click();
  }
  await page.waitForFunction(() => /Resume orders/i.test(document.getElementById("emergency")?.textContent || ""), null, { timeout: 10000 });
  // Restore emergency stop off
  await page.locator("#emergency").click();
  await page.locator("#confirm[open]").waitFor().catch(() => {});
  if (await page.locator("#confirm").evaluate((d) => d.open)) {
    await page.locator('#confirm button[value="confirm"]').click();
  }
  await page.waitForFunction(() => /Emergency stop/i.test(document.getElementById("emergency")?.textContent || ""), null, { timeout: 10000 });

  // 9: Backend-down banner works
  await page.route("**/api/**", (r) => r.abort());
  await page.evaluate(() => { fetch("/api/dashboard").catch(() => {}); fetch("/api/dashboard").catch(() => {}); });
  await page.locator('[data-testid="backend-banner"]').waitFor();
  await page.unrouteAll({ behavior: "ignoreErrors" });

  // 10: Upstox auth-expired banner links to #settings/market-data
  await page.route("**/api/upstox/status", (r) => r.fulfill({ json: { enabled: true, token_status: "EXPIRED", websocket: "AUTH_FAILED" } }));
  await page.evaluate(() => { location.hash = "#discover"; });
  await page.waitForTimeout(100);
  await page.evaluate(() => { document.documentElement.dataset.marketMode = "upstox"; });
  const authLink = page.locator('[data-testid="upstox-auth-banner"] a');
  await authLink.waitFor({ timeout: 10000 });
  assert.equal(await authLink.getAttribute("href"), "#settings/market-data", "auth banner links to Settings > Market Data");
  await page.unrouteAll({ behavior: "ignoreErrors" });

  // 11: DEMO badge renders next to PAPER MODE when demo-status returns true
  await page.route("**/api/demo-status", (r) => r.fulfill({ json: { demo: true } }));
  await page.goto(url + "/#home");
  await page.reload();
  await page.waitForFunction(() => document.documentElement.dataset.nexusWorkspace === "home");
  await page.locator(".demo-chip").waitFor();
  assert.match(await page.locator(".demo-chip").innerText(), /DEMO/);
  await page.unrouteAll({ behavior: "ignoreErrors" });

  // 12: Unknown route toast + confirm dialog API
  await page.evaluate(() => { location.hash = "#definitely-missing-step1"; });
  await page.waitForFunction(() => document.documentElement.dataset.nexusWorkspace === "home");
  assert.match(await page.locator("#toast").innerText(), /Unknown view/);

  // 13: Start Session drawer includes all required fields & collapsed advanced caps
  await page.locator("#m-start").click();
  await page.locator("#home-session-drawer[open]").waitFor();
  for (const id of ["#hs-mode", "#hs-duration", "#hs-winddown_minutes", "#hs-capital_rupees", "#hs-max_daily_loss_rupees", "#hs-strategy", "#hs-end_policy"]) {
    assert.ok(await page.locator(id).count() === 1, `session drawer field ${id}`);
  }
  assert.equal(await page.locator("#hs-advanced").evaluate((d) => d.open), false, "advanced section collapsed");
  await page.locator("#hs-advanced > summary").click();
  for (const id of ["#hs-max_position_risk_rupees", "#hs-ai_calls", "#hs-ai_paid_usd", "#hs-ai_daily_usd", "#hs-ai_monthly_usd", "#hs-symbols", "#hs-intraday_entry_end", "#hs-intraday_square_off"]) {
    assert.ok(await page.locator(id).isVisible(), `advanced session field ${id} visible`);
  }
  await page.keyboard.press("Escape");

  // 14: Compact monitor & recovery/system/upstox/settings routes still work
  await page.goto(url + "/?compact=1#monitor");
  await page.waitForFunction(() => document.documentElement.dataset.nexusView === "monitor");
  assert.ok(await page.locator("html.compact-window").count() === 1, "compact monitor mode active");
  for (const [h, expWs] of [["#recovery", "settings"], ["#system", "settings"], ["#upstox", "settings"], ["#settings/market-data", "settings"], ["#settings/trading-risk", "settings"]]) {
    await page.goto(url + "/" + h);
    await page.waitForFunction((w) => document.documentElement.dataset.nexusWorkspace === w, expWs);
  }
  assert.equal(await page.locator(".exchange-switch").count(), 1, "no duplicate exchange card in settings");

  // 15: Console errors check (tolerate expected abort/restart network messages from deliberate outage & restart tests)
  const errs = log.errors.filter((e) => !/ERR_FAILED|ERR_CONNECTION_REFUSED|Failed to load resource|409|503/.test(e));
  assert.deepEqual(errs, [], `unexpected console errors: ${errs.join("; ")}`);
  console.log("home-header OK");
} finally {
  await browser?.close().catch(() => {});
  await stopServer();
  removeDir(dir);
}
