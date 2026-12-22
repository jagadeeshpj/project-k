// Phase 2 Step 2 verification: Unified DISCOVER workspace (all 15 items in §5).
// Uses isolated temp DB + mocked read-only opportunity/flow/block responses; NEVER places or submits any paper order.
import assert from "node:assert/strict";
import { chromium } from "playwright";
import { startServer, stopServer } from "../lib/server.mjs";
import { collectConsole, assertNoOverflow, VIEWPORTS } from "../lib/checks.mjs";

const ROWS = [
  { symbol: "INFY", name: "Infosys Ltd", exchange: "NSE", price: 1850.5, change: 2.4, technical: 84.5, volume: 1200000, relative_volume: 1.9, turnover: 22e7, sector: "IT", stage: "Risk approved", outcome: "APPROVED", risk_state: "PASSED", freshness: "LIVE", observed_at: 1765400000, qualified: true },
  { symbol: "BSE:TRIDENT", name: "Trident Ltd", exchange: "BSE", price: 32.1, change: -1.6, technical: 48.0, volume: 450000, relative_volume: 0.9, turnover: 1.4e7, sector: "Textiles", stage: "Technical only", outcome: "WATCHLIST", risk_state: "REVIEW_REQUIRED", freshness: "STALE", reason: "Stale quotes", observed_at: 1765390000, qualified: false },
  { symbol: "RELIANCE", name: "Reliance Industries", exchange: "NSE", price: 2980.0, change: 1.3, technical: 78.0, volume: 980000, relative_volume: 1.6, turnover: 29e7, sector: "Energy", stage: "AI reviewed", outcome: "INSUFFICIENT_DATA", risk_state: "REVIEW_REQUIRED", freshness: "HISTORICAL", reason: "Missing intraday depth", observed_at: 1765395000, qualified: false },
  { symbol: "SMALLCAP", name: "Smallcap Co", exchange: "NSE", price: 112.0, change: -0.5, technical: 31.0, volume: 12000, relative_volume: 0.4, turnover: 1.3e6, sector: "Pharma", stage: "Technical only", outcome: "REJECTED", risk_state: "BLOCKED", reason: "Investor gate HOLD", freshness: "UNAVAILABLE", observed_at: 1765380000, qualified: false },
];

const FLOW = {
  quote_overall: "SIMULATED",
  universe_size: 2,
  counts: { eligible: 2, bullish: 2, bearish: 0, neutral: 0, excluded: 0 },
  bullish: [
    { symbol: "INFY", confluence: "5/5", agree: 5, flow_strength: 88.2, setup_score: 79.1, rupee_flow_cr: 24.5, vwap: 1840.2, poc: 1835.0, data_source: "SIMULATED", as_of: 1765400200 },
    { symbol: "RELIANCE", confluence: "4/5", agree: 4, flow_strength: 72.0, setup_score: 69.5, rupee_flow_cr: 12.1, vwap: 2971.0, poc: 2965.0, data_source: "SIMULATED", as_of: 1765400200 },
  ],
  bearish: [],
  neutral: [],
};

const BLOCKS = {
  built_at: 1765400200,
  universe_scope: "NSE_FO",
  quote_overall: "SIMULATED",
  active: [
    { symbol: "INFY", exchange: "NSE", side: "BULL", status: "RETESTED_HELD", zone_low: 1825, zone_high: 1838, distance_pct: 0.4, invalidation: 1820 },
  ],
  excluded: [
    { symbol: "RELIANCE", exchange: "NSE", side: "BULL", status: "MITIGATED", zone_low: 2950, zone_high: 2962, distance_pct: -0.3, invalidation: 2945 },
  ],
  counts: { active: 1, excluded: 1 },
};

let browser;
try {
  const url = await startServer({ port: 8797 });
  browser = await chromium.launch({ channel: "msedge" });
  const page = await browser.newPage({ viewport: VIEWPORTS["1366x768"] });
  page.setDefaultTimeout(10000);
  const log = collectConsole(page);

  const oppCalls = [];
  await page.route("**/api/opportunities?*", (r) => {
    const u = new URL(r.request().url());
    const ex = u.searchParams.get("exchange") || "BOTH";
    const q = (u.searchParams.get("q") || "").toLowerCase();
    oppCalls.push(u.search);
    const out = ROWS.filter((row) => (ex === "BOTH" || row.exchange === ex) && (!q || `${row.symbol} ${row.name} ${row.sector}`.toLowerCase().includes(q)));
    return r.fulfill({ json: { rows: out, total: out.length, coverage: { universe: 8914, eligible: 5000, scanned: 5000, fresh: 1, stale: 1, unavailable: 1, ranked: 1, source: "HISTORICAL", scan_status: "COMPLETED" } } });
  });
  await page.route("**/api/discovery*", (r) => r.fulfill({ json: { coverage: { universe: 8914, eligible: 5000, scanned: 5000, fresh: 1, stale: 1, unavailable: 1, snapshot_at: 1765400200, market_phase: "CLOSED", scan_status: "COMPLETED" } } }));
  await page.route("**/api/order-flow/market-flow*", (r) => r.fulfill({ json: FLOW }));
  await page.route("**/api/order-flow/order-blocks*", (r) => r.fulfill({ json: BLOCKS }));
  await page.route("**/api/investment/ipos*", (r) => r.fulfill({ json: { rows: [{ company_name: "Test IPO Ltd", issue_type: "Book Built", bidding_start_date: "2026-12-22", bidding_end_date: "2026-12-24", maximum_price: 250 }] } }));
  await page.route("**/api/intelligence/events*", (r) => r.fulfill({ json: [{ symbol: "INFY", category: "results", title: "Q3 results filing", materiality: 80, published_at: 1765400000 }] }));
  await page.route("**/api/watchlists", (r) => r.fulfill({ json: [{ id: "wl-1", name: "Core Focus", members: 1 }] }));
  await page.route("**/api/watchlists/wl-1", (r) => r.fulfill({ json: { id: "wl-1", name: "Core Focus", members: [{ trading_symbol: "INFY", symbol: "INFY" }] } }));

  // 1. Discover loads correctly + global header/safety intact (Item 1, 14)
  await page.goto(url + "/#discover");
  const root = page.locator("#ws-discover");
  await root.locator("tbody tr.disc-row").first().waitFor();
  assert.equal(await root.locator("tbody tr.disc-row").count(), 4, "4 rows loaded");
  assert.equal(await page.locator("#exchange-switch").count(), 1, "single global exchange selector");
  assert.ok(await page.locator("#emergency").isVisible(), "Emergency Stop visible");
  assert.ok(await page.locator('[data-testid="real-broker-locked"]').isVisible(), "Real broker lock visible");
  assert.equal(await root.locator(".ws-metric").count(), 6, "max 6 KPI tiles");
  assertNoOverflow(page);

  // 8 & 9. Missing/stale/historical evidence clearly identified; historical never labelled LIVE
  const covText = await root.locator(".disc-cov-panel").innerText();
  assert.match(covText, /HISTORICAL \/ CACHED/);
  assert.doesNotMatch(covText, /\bLIVE\b/);
  const bodyText = await root.locator("tbody").innerText();
  assert.match(bodyText, /STALE/);
  assert.match(bodyText, /UNAVAILABLE/);
  assert.match(bodyText, /HISTORICAL/);

  // 4. Ranking consistent (Rank 1 = INFY score 84.5, sorting works without network requests)
  const beforeSortCalls = oppCalls.length;
  await root.locator("thead button", { hasText: "Score" }).click();
  assert.equal(await root.locator("tbody tr.disc-row").first().getAttribute("data-symbol"), "INFY", "highest score first");
  assert.equal(oppCalls.length, beforeSortCalls, "sorting triggers 0 network requests");

  // 2. Global NSE/BSE selector filters Discover cleanly
  await page.locator('#exchange-switch button[data-exchange="BSE"]').click();
  await page.waitForFunction(() => document.querySelectorAll("#ws-discover tbody tr.disc-row").length === 1);
  assert.equal(await root.locator("tbody tr.disc-row").first().getAttribute("data-symbol"), "BSE:TRIDENT");
  await page.locator('#exchange-switch button[data-exchange="BOTH"]').click();
  await page.waitForFunction(() => document.querySelectorAll("#ws-discover tbody tr.disc-row").length === 4);

  // 12. Ordinary local filter changes trigger ZERO duplicate requests
  const beforeLocalCalls = oppCalls.length;
  await page.locator("#disc-direction").selectOption("bullish");
  assert.equal(await root.locator("tbody tr.disc-row").count(), 2, "bullish filter leaves INFY + RELIANCE");
  await page.locator("#disc-freshness").selectOption("stale");
  assert.equal(await root.locator("tbody tr.disc-row").count(), 0);
  await page.locator("#disc-direction").selectOption("all");
  await page.locator("#disc-freshness").selectOption("all");
  assert.equal(oppCalls.length, beforeLocalCalls, "local direction/freshness filters trigger 0 network calls");

  // 3. Search & watchlist filtering
  await page.locator("#disc-search").fill("reliance");
  await page.waitForTimeout(50);
  assert.equal(await root.locator("tbody tr.disc-row").count(), 1);
  assert.equal(await root.locator("tbody tr.disc-row").first().getAttribute("data-symbol"), "RELIANCE");
  await page.locator("#disc-search").fill("");
  await page.waitForTimeout(380);
  await page.locator('[data-testid="lens-watchlist"]').click();
  await page.locator("#disc-advanced > summary").click();
  await page.locator("#disc-watchlist").selectOption("wl-1");
  await page.waitForFunction(() => document.querySelectorAll("#ws-discover tbody tr.disc-row").length === 1);
  assert.equal(await root.locator("tbody tr.disc-row").first().getAttribute("data-symbol"), "INFY");
  await page.locator("#disc-advanced > summary").click();
  await page.locator('[data-testid="lens-ranked"]').click();
  await page.waitForFunction(() => document.querySelectorAll("#ws-discover tbody tr.disc-row").length === 4);

  // 5. Dynamic Order Flow columns appear when enabled & disappear when disabled; uncovered rows say "No F&O flow"
  assert.equal(await root.locator("thead th", { hasText: "Confluence" }).count(), 0, "Flow cols hidden initially");
  await page.locator('[data-testid="chip-order-flow"]').click();
  await root.locator("thead th", { hasText: "Confluence" }).waitFor();
  for (const h of ["Confluence", "Flow strength", "CVD", "VWAP / POC"]) {
    assert.equal(await root.locator("thead th", { hasText: h }).count(), 1, `Flow column ${h} shown`);
  }
  assert.match(await root.locator('tr[data-symbol="SMALLCAP"]').innerText(), /No F&O flow/);
  assert.match(await root.locator(".disc-overlay-note").innerText(), /NSE F&O instruments only/);
  await page.locator('[data-testid="chip-order-flow"]').click();
  assert.equal(await root.locator("thead th", { hasText: "Confluence" }).count(), 0, "Flow cols hidden again");

  // 6. Dynamic Order Block columns appear when enabled & disappear when disabled; uncovered rows say "No active OB"
  assert.equal(await root.locator("thead th", { hasText: "Order Block" }).count(), 0, "OB cols hidden initially");
  await page.locator('[data-testid="chip-order-blocks"]').click();
  await root.locator("thead th", { hasText: "Order Block" }).waitFor();
  for (const h of ["Order Block", "Retest / Invalidation"]) {
    assert.equal(await root.locator("thead th", { hasText: h }).count(), 1, `OB column ${h} shown`);
  }
  assert.match(await root.locator('tr[data-symbol="INFY"]').innerText(), /RETESTED_HELD/);
  assert.match(await root.locator('tr[data-symbol="SMALLCAP"]').innerText(), /No active OB/);
  await page.locator('[data-testid="chip-order-blocks"]').click();
  assert.equal(await root.locator("thead th", { hasText: "Order Block" }).count(), 0, "OB cols hidden again");

  // 7. IPO and Corporate Event lenses behave correctly
  await page.locator('[data-testid="lens-ipos"]').click();
  await root.getByText("Test IPO Ltd").waitFor();
  await page.locator('[data-testid="lens-events"]').click();
  await root.getByText("Q3 results filing").waitFor();
  await page.locator('[data-testid="lens-ranked"]').click();
  await root.locator("tbody tr.disc-row").first().waitFor();

  // 10 & 11. Start Research drawer uses existing workflow without freezing UI
  await page.locator('tr[data-symbol="INFY"] input[type="checkbox"]').click();
  assert.match(await page.locator("#disc-start-research").innerText(), /Start Research \(1\)/);
  await page.locator("#disc-start-research").click();
  await page.locator("#disc-research-drawer[open]").waitFor();
  assert.equal(await page.locator("#dr-symbols").inputValue(), "INFY");
  await page.locator("#dr-submit").click();
  await page.locator("#dr-msg").filter({ hasText: /Research started/i }).waitFor({ timeout: 15000 });
  await page.keyboard.press("Escape");
  // UI stays responsive while research runs
  await page.locator("#disc-direction").selectOption("bullish");
  assert.equal(await root.locator("tbody tr.disc-row").count(), 2);

  // 13. Keyboard shortcuts & desktop 1920x1080 overflow check
  await page.setViewportSize(VIEWPORTS["1920x1080"]);
  await assertNoOverflow(page);
  await page.keyboard.press("g");
  await page.keyboard.press("h");
  await page.waitForFunction(() => document.documentElement.dataset.nexusWorkspace === "home");
  await page.keyboard.press("g");
  await page.keyboard.press("d");
  await page.waitForFunction(() => document.documentElement.dataset.nexusWorkspace === "discover");

  assert.deepEqual(log.errors.filter((e) => !/ERR_FAILED|Failed to load resource/.test(e)), [], "console errors");
  console.log("discover OK");
} finally {
  await browser?.close();
  await stopServer();
}
