import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { existsSync, mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { chromium } from "playwright";
import { startServer, stopServer, removeDir } from "../lib/server.mjs";
import { collectConsole, assertNoOverflow, VIEWPORTS } from "../lib/checks.mjs";

// Full deterministic UI paper-trading workflow (fixture mode, zero live broker calls):
// Radar -> Research Terminal -> Guardian Paper Ticket -> Preview -> Investor Gate PASS -> BUY fill -> Portfolio update -> SELL -> Realised P&L & Reconcile OK
const root = resolve(import.meta.dirname, "..", "..", "..");
const py = [join(root, ".venv"), join(root, "..", "project-k-main", ".venv")].map((b) => join(b, "Scripts", "python.exe")).find(existsSync);
const dir = mkdtempSync(join(tmpdir(), "nexus-p6-"));
const db = join(dir, "paper-wf.db");
let browser;
try {
  const url = await startServer({ port: 8781, db });
  execFileSync(py, ["-I", "-c", `import sys;sys.path[:0]=[r'${root}',r'${root}/tests']
from backend.core import Store
from gate_helpers import seed_pass
seed_pass(Store(r'${db}'), 'INFY')`], { cwd: root });

  browser = await chromium.launch({ channel: "msedge" });
  const page = await browser.newPage({ viewport: VIEWPORTS["1366x768"] });
  page.setDefaultTimeout(10000);
  const log = collectConsole(page);

  // 1. Discover
  await page.goto(url + "/#discover");
  await page.locator("#ws-discover").getByText("Universe").waitFor();

  // 2. AI Research
  await page.goto(url + "/#ai-research");
  await page.locator("#ws-ai-research").waitFor();

  // 3. Unified Portfolio Workspace + Single Shared Paper Order Ticket drawer
  await page.goto(url + "/#portfolio");
  const ws = page.locator("#ws-portfolio");
  await ws.getByTestId("guardian-data-status").waitFor();
  const shellText = await page.locator("header, #nexus-header, body").first().innerText();
  assert.match(shellText, /PAPER MODE/);
  assert.match(shellText, /REAL BROKER (ORDER|ORDERS )?LOCKED|LIVE LOCKED/i);
  assert.match(await ws.getByTestId("guardian-data-status").innerText(), /SIMULATED/);
  assert.match(await ws.getByTestId("guardian-data-status").innerText(), /RECONCILE OK/);

  // Open the single shared Paper Order Ticket drawer
  await ws.getByTestId("open-paper-ticket").click();
  await page.locator("#paper-order-drawer[open]").waitFor();
  assert.equal(await page.locator('[data-testid="paper-order-ticket"]').count(), 1, "exactly 1 shared paper order ticket");
  assert.equal(await page.locator("#pt-submit").isDisabled(), true, "manual confirmation required before submit");

  // 4. Preview BUY 1 INFY
  await page.locator("#pt-symbol").fill("INFY");
  await page.locator("#pt-side").selectOption("BUY");
  await page.locator("#pt-type").selectOption("MARKET");
  await page.locator("#pt-qty").fill("1");
  await page.locator("#pt-preview").click();
  await page.waitForFunction(() => /FILL/.test(document.querySelector('[data-testid="paper-ticket-output"]')?.textContent || ""));

  // 5. Submit BUY 1 INFY (simulated fill, requires manual confirm checkbox)
  await page.locator("#pt-manual-confirm").check();
  await page.locator("#pt-submit").click();
  await page.waitForFunction(() => /PAPER ORDER FILLED.*BUY 1\/1 INFY/.test(document.querySelector('[data-testid="paper-ticket-output"]')?.textContent || ""));
  await page.keyboard.press("Escape");

  // Verify position in Positions & Orders -> Positions
  await page.goto(url + "/#portfolio/positions");
  await ws.locator("table.ws-table tbody tr", { hasText: "INFY" }).waitFor();

  // 6. Submit SELL 1 INFY via shared drawer (realised P&L update)
  await ws.getByTestId("open-paper-ticket").click();
  await page.locator("#paper-order-drawer[open]").waitFor();
  await page.locator("#pt-symbol").fill("INFY");
  await page.locator("#pt-side").selectOption("SELL");
  await page.locator("#pt-manual-confirm").check();
  await page.locator("#pt-submit").click();
  await page.waitForFunction(() => /PAPER ORDER FILLED.*SELL 1\/1 INFY/.test(document.querySelector('[data-testid="paper-ticket-output"]')?.textContent || ""));
  await page.keyboard.press("Escape");

  await page.goto(url + "/#portfolio/positions");
  await ws.getByText("No open paper positions.").waitFor();
  await ws.getByTestId("seg-fills").click();
  await ws.locator("table.ws-table tbody tr", { hasText: "INFY" }).first().waitFor();
  assert.match(await ws.getByTestId("guardian-data-status").innerText(), /RECONCILE OK/);

  await assertNoOverflow(page);
  assert.deepEqual(log.errors, [], "console errors: " + log.errors.join("; "));
  console.log("paper-trading-workflow OK");
} finally {
  await browser?.close();
  await stopServer();
  removeDir(dir);
}
