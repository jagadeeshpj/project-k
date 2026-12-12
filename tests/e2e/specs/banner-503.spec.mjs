import assert from "node:assert/strict";
import { chromium } from "playwright";
import { startServer, stopServer } from "../lib/server.mjs";

// Upstox-disconnected 503s on a healthy backend must not raise the "backend is not running" banner.
let browser;
try {
  const url = await startServer({ port: 8831 });
  browser = await chromium.launch({ channel: "msedge" });
  const page = await browser.newPage();
  await page.goto(url + "/#terminal");
  await page.waitForLoadState("networkidle");
  await page.route("**/api/dashboard*", (r) => r.fulfill({ status: 503, json: { detail: "Upstox is disconnected" } }));
  await page.evaluate(async () => { for (let i = 0; i < 3; i++) await fetch("/api/dashboard"); });
  await page.waitForTimeout(500);
  assert.equal(await page.locator("[data-testid=backend-banner]").count(), 0, "503 with healthy /api/health: no banner");
  await page.route("**/api/**", (r) => r.abort());
  await page.evaluate(() => { fetch("/api/dashboard").catch(() => {}); fetch("/api/dashboard").catch(() => {}); });
  await page.locator("[data-testid=backend-banner]").waitFor();
  console.log("banner-503 OK");
} finally {
  await browser?.close();
  await stopServer();
}
