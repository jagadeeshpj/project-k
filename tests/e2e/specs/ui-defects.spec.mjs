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

  // 1) IPOs are requested only when the IPO tab opens
  await page.route("**/api/investment/ipos*", (r) => r.fulfill({ json: { rows: [] } }));
  await page.goto(url + "/#radar");
  await page.locator("#ws-radar .ws-tabs a[aria-current=page]", { hasText: "Ranked" }).waitFor();
  await page.locator("#ws-radar").getByText("Universe").waitFor();
  assert.equal(hit(/investment\/ipos/), 0, "no IPO request on Radar load");
  await page.locator("#ws-radar .ws-tabs a", { hasText: "IPOs" }).click();
  await page.locator("#ws-radar").getByText("No upcoming IPOs reported.").waitFor();
  assert.ok(hit(/investment\/ipos/) >= 1, "IPO request when the tab opens");

  // 5) sub-routes without a tab land on a real tab, with the URL and label corrected
  for (const [from, to, label] of [["funnel", "ranked", "Ranked"], ["governance", "events", "Events"], ["long-term", "ranked", "Ranked"], ["nonsense", "ranked", "Ranked"]]) {
    await page.goto(url + "/#mission");
    await page.evaluate((h) => { location.hash = h; }, `#radar/${from}`);
    await page.locator(`#ws-radar .ws-tabs a[aria-current=page]`, { hasText: label }).waitFor();
    assert.equal(await page.evaluate(() => location.hash), `#radar/${to}`, `${from} redirects`);
  }

  // 4) Mission has one "Mission Control" heading
  await page.goto(url + "/#mission");
  await page.locator("#ws-mission .mission-pipeline").waitFor();
  assert.equal(await page.locator("#ws-mission h1").count(), 0, "no second h1 inside the workspace");
  assert.equal(await page.locator("h1", { hasText: "Mission Control" }).count(), 1, "single page heading");

  // 2) counters: eligible never above universe; one label per scope
  await page.locator("#ws-mission .pipe-stage", { hasText: "Universe" }).waitFor();
  const cov = (await (await page.request.get(url + "/api/discovery")).json()).coverage;
  assert.ok(cov.eligible == null || cov.universe >= cov.eligible, `universe ${cov.universe} >= eligible ${cov.eligible}`);
  const pipe = await page.locator("#ws-mission .mission-pipeline").innerText();
  assert.match(pipe, /Attempted/i); assert.doesNotMatch(pipe, /Screened/i);
  await page.locator("#ws-mission [data-testid=scan-progress]").waitFor();
  assert.match(await page.locator("#ws-mission .sl-top").innerText(), /Shortlist scan/i);

  // 3) Research Terminal: no financials request when the instrument has no ISIN; request when it has
  await page.route("**/api/buddy-analysis/NOISIN", (r) => r.fulfill({ json: { symbol: "NOISIN", price: { state: "unavailable", reason: "x" }, gate: { state: "unavailable", reason: "x" },
    trend: { state: "unavailable", reason: "x" }, financials: { state: "unavailable", reason: "not an eligible company ISIN" }, reasons_to_buy: [], reasons_to_avoid: [], entry_conditions: [], downside_risks: [] } }));
  await page.route("**/api/buddy-analysis/WITHISIN", (r) => r.fulfill({ json: { symbol: "WITHISIN", financials: { state: "ok", rows: [] } } }));
  await page.route("**/api/investment/financials/*", (r) => r.fulfill({ json: { rows: [], sources: {}, limitations: "none" } }));
  for (const [sym, expectCall] of [["NOISIN", false], ["WITHISIN", true]]) {
    requests.length = 0;
    await page.goto(url + "/#mission");
    await page.evaluate((s) => window.NexusStore.set("symbol", s), sym);
    await page.goto(url + "/#research-terminal/financials");
    await page.locator("#ws-research-terminal .rt-bar").waitFor();
    if (expectCall) await page.locator("#ws-research-terminal").getByText("The data provider returned no statements").waitFor();
    else await page.locator("#ws-research-terminal").getByText("Financial statements unavailable: not an eligible company ISIN").waitFor();
    assert.equal(hit(/investment\/financials\//) > 0, expectCall, `${sym} financials request`);
  }

  // 6) Buddy drawer closes when the workspace changes
  await page.goto(url + "/#mission");
  await page.locator("#m-ask").click();
  await page.locator("#buddy-drawer").waitFor({ state: "visible" });
  await page.locator("a[href='#radar']").first().click();
  await page.locator("#buddy-drawer").waitFor({ state: "hidden" });
  console.log("ui-defects OK");
} finally {
  await browser?.close();
  await stopServer();
}
