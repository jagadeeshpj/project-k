import assert from "node:assert/strict";
import { chromium } from "playwright";
import { startServer, stopServer } from "../lib/server.mjs";
import { collectConsole } from "../lib/checks.mjs";

// UI defects from docs/handover/ui-verification.md. Fixture server, no network. Port 8874 (never 8001/8790).
let browser;
try {
  const url = await startServer({ port: Number(process.env.UI_DEFECTS_PORT || 8874) });
  browser = await chromium.launch({ channel: "msedge" });
  const page = await browser.newPage({ viewport: { width: 1366, height: 768 } });
  page.setDefaultTimeout(8000);
  collectConsole(page);
  const requests = [];
  page.on("request", (r) => requests.push(r.url()));
  const hit = (re) => requests.filter((u) => re.test(u)).length;

  // 1) IPOs are requested only when the IPO lens opens
  await page.route("**/api/investment/ipos*", (r) => r.fulfill({ json: { rows: [] } }));
  await page.goto(url + "/#discover");
  await page.locator('[data-testid="lens-ranked"][aria-pressed="true"]').waitFor();
  await page.locator("#ws-discover").getByText("Universe").waitFor();
  assert.equal(hit(/investment\/ipos/), 0, "no IPO request on Discover load");
  await page.locator('[data-testid="lens-ipos"]').click();
  await page.locator("#ws-discover").getByText("No upcoming IPOs reported.").waitFor();
  assert.ok(hit(/investment\/ipos/) >= 1, "IPO request when the lens opens");

  // 5) sub-routes without a lens land on a real lens, with the URL and chip corrected
  for (const [from, to, testid] of [["funnel", "ranked", "lens-ranked"], ["governance", "events", "lens-events"], ["long-term", "ranked", "lens-ranked"], ["nonsense", "ranked", "lens-ranked"]]) {
    await page.goto(url + "/#home");
    await page.evaluate((h) => { location.hash = h; }, `#radar/${from}`);
    await page.locator(`[data-testid="${testid}"][aria-pressed="true"]`).waitFor();
    assert.equal(await page.evaluate(() => location.hash), `#radar/${to}`, `${from} redirects`);
  }

  // 4) Home has one "Home" heading and single-line 5-stage pipeline; System Details holds shortlist telemetry
  await page.goto(url + "/#home");
  await page.locator("#ws-home .home-pipeline").waitFor();
  assert.equal(await page.locator("#ws-home h1").count(), 0, "no second h1 inside the workspace");
  assert.equal(await page.locator("h1", { hasText: "Home" }).count(), 1, "single page heading");

  // 2) counters: eligible never above universe; one label per scope
  await page.locator("#ws-home .pipe-stage", { hasText: "Universe" }).waitFor();
  const cov = (await (await page.request.get(url + "/api/discovery")).json()).coverage;
  assert.ok(cov.eligible == null || cov.universe >= cov.eligible, `universe ${cov.universe} >= eligible ${cov.eligible}`);
  const pipe = await page.locator("#ws-home .home-pipeline").innerText();
  assert.match(pipe, /Universe[\s\S]*Eligible[\s\S]*Researched[\s\S]*Qualified[\s\S]*Blocked/i);
  await page.locator("#home-system-details > summary").click();
  await page.locator("#ws-home [data-testid=scan-progress]").waitFor();
  assert.match(await page.locator("#ws-home .sl-top").innerText(), /Shortlist scan/i);

  // 3) Research Terminal: no financials request when the instrument has no ISIN; request when it has
  await page.route("**/api/buddy-analysis/NOISIN", (r) => r.fulfill({ json: { symbol: "NOISIN", price: { state: "unavailable", reason: "x" }, gate: { state: "unavailable", reason: "x" },
    trend: { state: "unavailable", reason: "x" }, financials: { state: "unavailable", reason: "not an eligible company ISIN" }, reasons_to_buy: [], reasons_to_avoid: [], entry_conditions: [], downside_risks: [] } }));
  await page.route("**/api/buddy-analysis/WITHISIN", (r) => r.fulfill({ json: { symbol: "WITHISIN", financials: { state: "ok", rows: [] } } }));
  await page.route("**/api/investment/financials/*", (r) => r.fulfill({ json: { rows: [], sources: {}, limitations: "none" } }));
  for (const [sym, expectCall] of [["NOISIN", false], ["WITHISIN", true]]) {
    requests.length = 0;
    await page.goto(url + "/#mission");
    await page.evaluate((s) => window.NexusStore.set("symbol", s), sym);
    await page.goto(url + "/#ai-research/fundamental");
    await page.locator("#ws-ai-research .air-bar").waitFor();
    if (expectCall) await page.locator("#ws-ai-research").getByText("The data provider returned no statements").waitFor();
    else await page.locator("#ws-ai-research").getByText("Financial statements unavailable: not an eligible company ISIN").waitFor();
    assert.equal(hit(/investment\/financials\//) > 0, expectCall, `${sym} financials request`);
  }

  // 6) Buddy drawer closes when the workspace changes
  await page.goto(url + "/#home");
  await page.locator("#ask-nexus").click();
  await page.locator("#buddy-drawer").waitFor({ state: "visible" });
  await page.locator("a[href='#discover']").first().click();
  await page.locator("#buddy-drawer").waitFor({ state: "hidden" });
  console.log("ui-defects OK");
} finally {
  await browser?.close();
  await stopServer();
}
