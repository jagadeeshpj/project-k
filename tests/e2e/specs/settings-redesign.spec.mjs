// Phase 6 verification: SETTINGS 5 logical groups, UDiFF import in Market Data, broker token UI hidden & locked.
import assert from "node:assert/strict";
import { chromium } from "playwright";
import { startServer, stopServer } from "../lib/server.mjs";
import { collectConsole, assertNoOverflow, VIEWPORTS } from "../lib/checks.mjs";

let browser;
try {
  const url = await startServer({ port: 8854 });
  browser = await chromium.launch({ channel: "msedge" });
  const page = await browser.newPage({ viewport: VIEWPORTS["1366x768"] });
  page.setDefaultTimeout(10000);
  const log = collectConsole(page);

  // Start at Home and actually click the Settings gear icon in the header
  await page.goto(url + "/#home");
  await page.locator("#header-settings").click();
  await page.locator('#workspace-tabs [role="tab"]').first().waitFor();
  const labels = (await page.locator('#workspace-tabs [role="tab"]').allInnerTexts()).map((t) => t.trim());
  assert.deepEqual(labels, ["Market Data", "AI Providers", "Trading & Risk", "Notifications", "System & Recovery"], "5 Settings groups");

  // Actually click EVERY ONE of the 5 tab buttons and verify hash, aria-selected, visible panel, and overflow
  const expectedTabs = [
    ["Market Data", "#settings/market-data"],
    ["AI Providers", "#settings/ai-providers"],
    ["Trading & Risk", "#settings/trading-risk"],
    ["Notifications", "#settings/notifications"],
    ["System & Recovery", "#settings/system-recovery"],
  ];
  for (const [label, hash] of expectedTabs) {
    const tabBtn = page.locator('#workspace-tabs [role="tab"]', { hasText: label });
    await tabBtn.click();
    await page.waitForFunction((h) => location.hash === h, hash);
    assert.equal(await tabBtn.getAttribute("aria-selected"), "true", `${label} aria-selected`);
    const panelInfo = await page.evaluate(() => {
      const root = document.getElementById("workspace-content");
      const vis = [...root.querySelectorAll("[data-views]")].filter((e) => !e.hidden && e.getClientRects().length > 0);
      return { count: vis.length, textLen: vis.map((e) => e.innerText.trim()).join("").length };
    });
    assert.ok(panelInfo.count >= 1 && panelInfo.textLen > 0, `${label} renders visible non-empty panel`);
    await assertNoOverflow(page);
  }

  // Verify UDiFF import mounted in Market Data and write-only broker token form hidden
  await page.locator('#workspace-tabs [role="tab"]', { hasText: "Market Data" }).click();
  await page.waitForFunction(() => location.hash === "#settings/market-data");
  assert.equal(await page.locator("#settings-udiff-form").count(), 1, "UDiFF import mounted in Market Data");
  assert.equal(await page.locator("#bc-token").count(), 0, "write-only broker token form hidden");
  // Ensure old routes remain functional
  for (const old of ["upstox", "providers", "risk", "notifications", "system", "recovery", "ai-router", "usage"]) {
    await page.evaluate((h) => { location.hash = `#${h}`; }, old);
    await page.waitForFunction(() => document.documentElement.dataset.nexusWorkspace === "settings");
  }

  assert.deepEqual(log.errors.filter((e) => !/Failed to load resource/.test(e)), [], "console errors");
  console.log("settings-redesign OK");
} finally {
  await browser?.close();
  await stopServer();
}
