import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { chromium } from "playwright";

const base = process.env.NEXUS_SCREENSHOT_URL || "http://127.0.0.1:8001";
const symbol = process.env.NEXUS_E2E_TEST_SYMBOL || "BSE:CHOLAHLDNG";
const browser = await chromium.launch({ channel: "msedge" });
const page = await browser.newPage({ viewport: { width: 1440, height: 990 } });
const pageErrors = [];
const consoleErrors = [];
page.on("pageerror", (error) => pageErrors.push(error.message));
page.on("console", (message) => { if (message.type() === "error") consoleErrors.push(message.text()); });

const dir = "docs/screenshots";
const title = (name) => page.getByRole("heading", { name, exact: true, level: 1 }).waitFor();
const api = async (path) => {
  const response = await page.request.get(base + path);
  assert(response.ok(), `${path} returned ${response.status()}`);
  return response.json();
};

try {
  await mkdir(dir, { recursive: true });
  const [monitored, coverage] = await Promise.all([api("/api/scanner"), api("/api/opportunities?view=all&limit=15")]);
  assert(!monitored.some((row) => row.symbol === symbol), "The selected test instrument must be outside the monitored set");
  assert(coverage.coverage.attempted > monitored.length, "Market observations must exceed the monitored set");
  await page.goto(base);
  await title("Command centre");
  await page.locator("#board-coverage").filter({ hasText: "catalog instruments" }).waitFor();
  await page.locator("#board-table table").waitFor();
  await page.screenshot({ path: `${dir}/corrected-command-centre.png` });

  await page.keyboard.press("Control+k");
  await page.locator("#palette-search").fill(symbol);
  await page.locator("#palette-instruments a").first().waitFor();
  assert((await page.locator("#palette-instruments").innerText()).includes("BSE"));
  await page.keyboard.press("ArrowDown");
  await page.screenshot({ path: `${dir}/corrected-global-search.png` });
  await Promise.all([page.waitForURL(`**/?symbol=${encodeURIComponent(symbol)}#chart`), page.keyboard.press("Enter")]);
  await title("Trading terminal");
  await page.locator("#instrument").filter({ hasText: symbol.replace(/^BSE:(.+)$/, "$1 · BSE") }).waitFor();
  await page.locator("#ohlc").filter({ hasText: /^O / }).waitFor();
  await page.locator("#quote-time").filter({ hasText: "Last recorded trade" }).waitFor();
  await page.locator("#company-financial-summary").filter({ hasText: "Annual results" }).waitFor();
  await page.locator("#company-research-summary").filter({ hasText: "Recorded AI research" }).waitFor();
  assert.equal(await page.locator("#company-research-link").getAttribute("href"), `/?symbol=${encodeURIComponent(symbol)}#market-research`);

  await page.locator('#rail a[href="#scanner"]').click();
  await title("Market scanner");
  await Promise.all([page.waitForResponse((response) => response.url().includes("view=all") && response.url().includes("limit=30")),
    page.locator("#board-view").selectOption("all")]);
  await page.locator("#board-page").filter({ hasText: /^1–30 of/ }).waitFor();
  await page.locator("#board-next:enabled").waitFor();
  await page.locator("#board-next").click();
  await page.locator("#board-page").filter({ hasText: /^31–/ }).waitFor();
  await page.locator("#board-previous").click();
  await page.locator("#board-page").filter({ hasText: /^1–/ }).waitFor();
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: `${dir}/corrected-market-scanner.png` });
  await Promise.all([page.waitForResponse((response) => response.url().includes("/api/opportunities?view=reviewed")),
    page.locator("#board-view").selectOption("reviewed")]);

  await page.locator('#rail a[href="#investment"]').click();
  await title("Investment intelligence");
  await page.locator("#investment-financial-form").waitFor();
  assert(await page.locator("#market-grid").isHidden());
  await page.reload();
  await title("Investment intelligence");
  await page.goBack();
  await title("Market scanner");
  await page.goForward();
  await title("Investment intelligence");
  await page.goto(base + "/?company=INFY#investment");
  await title("Investment intelligence");
  await page.getByRole("button", { name: "Load financials" }).click();
  await page.locator("#investment-financial-grid tbody tr").first().waitFor();
  await page.locator("#investment-ipo-stage").selectOption("listed");
  await page.getByRole("button", { name: "Find IPOs" }).click();
  await page.locator("#investment-ipo-grid tbody tr").first().waitFor();
  await page.screenshot({ path: `${dir}/corrected-investment-intelligence.png` });

  const sidebar = await page.locator("#rail a").evaluateAll((links) => links.map((link) => [link.hash, link.lastChild.textContent.trim()]));
  for (const [hash, label] of sidebar) {
    await page.locator(`#rail a[href="${hash}"]`).click();
    await title(label);
    assert(await page.locator(`[data-views~="${hash.slice(1)}"]`).evaluateAll((panels) => panels.some((panel) => !panel.hidden)), label);
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(base + "/#scanner");
  await title("Market scanner");
  await page.locator("#board-table table").waitFor();
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), "Mobile viewport overflow");
  assert.deepEqual(pageErrors, []);
  assert.deepEqual(consoleErrors, []);
  console.log(`Verified off-subscription symbol ${symbol}, ${coverage.coverage.attempted} scanned vs ${monitored.length} monitored, ${sidebar.length} sidebar routes, and desktop/mobile layout.`);
} finally {
  await browser.close();
}
