import assert from "node:assert/strict";
import { chromium } from "playwright";
import { startServer, stopServer } from "../lib/server.mjs";
import { collectConsole, assertNoOverflow, VIEWPORTS } from "../lib/checks.mjs";

let browser;
try {
  const url = await startServer({ port: 8783 });
  browser = await chromium.launch({ channel: "msedge" });
  const page = await browser.newPage({ viewport: VIEWPORTS["1366x768"] });
  page.setDefaultTimeout(10000);
  const log = collectConsole(page);

  // 1. Market Flow
  await page.goto(url + "/#order-flow/flow");
  const ws = page.locator("#ws-order-flow");
  await ws.getByText("Top Bullish Flow Setups").waitFor();
  const text = await ws.innerText();
  assert.match(text, /PAPER MODE/);
  assert.match(text, /REAL BROKER ORDER: LOCKED/);
  assert.match(text, /never BUY ELIGIBLE/);
  await ws.getByRole("button", { name: "Strongest Order Flow" }).click();
  await ws.getByRole("button", { name: "Momentum + Flow" }).click();
  await assertNoOverflow(page);

  // 2. Order Blocks
  await ws.locator('.ws-tabs a[href="#order-flow/blocks"]').click();
  await ws.getByText("Active Bullish & Bearish Order Blocks").waitFor();
  await ws.locator("svg.of-svg").first().waitFor();
  await assertNoOverflow(page);

  // 3. Volume Profile
  await ws.locator('.ws-tabs a[href="#order-flow/profile"]').click();
  await ws.getByText("Volume-at-Price Distribution").waitFor();
  await ws.locator("svg.of-svg").first().waitFor();
  await assertNoOverflow(page);

  // 4. Edge Analytics + Backtest Runner
  await ws.locator('.ws-tabs a[href="#order-flow/edge"]').click();
  await ws.getByText("Cost-Aware Backtester").waitFor();
  await ws.getByRole("button", { name: "Run Backtest" }).click();
  await ws.getByTestId("of-backtest-output").locator("table.ws-table").waitFor();
  await assertNoOverflow(page);

  // Check 1920x1080
  await page.setViewportSize(VIEWPORTS["1920x1080"]);
  await ws.locator('.ws-tabs a[href="#order-flow/flow"]').click();
  await ws.getByText("Top Bullish Flow Setups").waitFor();
  await assertNoOverflow(page);

  assert.deepEqual(log.errors, [], "console errors: " + log.errors.join("; "));
  console.log("order-flow OK");
} finally {
  await browser?.close();
  await stopServer();
}
