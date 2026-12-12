import assert from "node:assert/strict";
import { chromium } from "playwright";
import { startServer, stopServer } from "../lib/server.mjs";
import { collectConsole, assertNoOverflow, shot, VIEWPORTS } from "../lib/checks.mjs";

let browser;
try {
  const url = await startServer({ port: 8776 });
  browser = await chromium.launch({ channel: "msedge" });
  const rows = await (await fetch(url + "/api/scanner")).json();
  const sym = rows[0].symbol;
  const page = await browser.newPage({ viewport: VIEWPORTS["1366x768"] });
  const log = collectConsole(page);
  await page.goto(`${url}/#research-terminal`);
  await page.locator("#rt-symbol").waitFor();
  await page.fill("#rt-symbol", sym);
  await page.press("#rt-symbol", "Enter");

  // overview: real data, provenance tags, gate panel mount
  await page.locator("#ws-research-terminal .ws-metric", { hasText: "Last" }).waitFor();
  assert.ok(await page.locator("#ws-research-terminal .rt-prov-v").count() > 0, "verified provenance tag");
  assert.ok(await page.locator("#rt-gate").count() === 1, "gate panel container");
  assert.ok(await page.locator("#ws-research-terminal h2", { hasText: "Reasons to buy" }).count() === 1);
  for (const size of ["1366x768", "1920x1080"]) { await page.setViewportSize(VIEWPORTS[size]); await assertNoOverflow(page); }
  await page.setViewportSize(VIEWPORTS["1366x768"]);
  await shot(page, "accel", "l6", "research-overview", "1366x768");

  for (const view of ["technicals", "corporate", "peers", "scenarios", "runs"]) {
    await page.evaluate((v) => { location.hash = `#research-terminal/${v}`; }, view);
    await page.locator(`#ws-research-terminal .ws-tabs a[aria-current="page"][href$="/${view}"]`).waitFor();
    await page.locator("#ws-research-terminal .rt-view").waitFor();
    await page.waitForFunction(() => !document.querySelector("#ws-research-terminal .ws-state.loading"));
    await assertNoOverflow(page);
  }
  // Analyse starts a research run through the existing endpoint
  await page.click("#rt-analyse");
  await page.locator("#ws-research-terminal .rt-status", { hasText: /Research run|Could not start research/ }).waitFor();
  const started = await page.locator(".rt-status").innerText();
  assert.match(started, /Research run \S+ started/, started);
  await page.evaluate(() => { location.hash = "#research-terminal/runs"; });
  await page.locator("#ws-research-terminal table.ws-table tbody tr").first().waitFor();

  // (fixture mode: trend-alignment answers 500 and is shown as unavailable; backend file not owned by this lane)
  // financials: no provider data in fixture mode -> honest unavailable state (its 4xx is the expected reason)
  await page.evaluate(() => { location.hash = "#research-terminal/financials"; });
  await page.locator("#ws-research-terminal .ws-state.unavailable", { hasText: "Financial statements unavailable" }).waitFor();
  await shot(page, "accel", "l6", "research-financials", "1366x768");

  // Buddy drawer: no provider configured -> unavailable, structured sections from real data
  await page.click("#rt-buddy");
  await page.locator("#buddy-drawer.open").waitFor();
  assert.equal(await page.inputValue("#bd-symbol"), sym);
  await page.click("#bd-analyse");
  await page.locator("#buddy-drawer .ws-state.unavailable", { hasText: "AI unavailable" }).waitFor();
  for (const title of ["Reasons to buy", "Reasons to avoid", "Entry conditions", "Downside risks", "Evidence", "Financials", "Corporate intelligence", "Future scenarios"])
    await page.locator("#buddy-drawer h3", { hasText: title }).first().waitFor();
  assert.equal(await page.locator("#buddy-drawer .bd-ai").count(), 0, "no fake AI answer");
  await shot(page, "accel", "l6", "buddy-unavailable", "1366x768");

  // enable the mocked provider, ask: round trip
  const saved = await page.evaluate(async () => (await fetch("/api/providers/ollama", { method: "PUT", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ enabled: true, model: "mock-model" }) })).status);
  assert.equal(saved, 200);
  await page.fill("#bd-question", "What are the key risks?");
  await page.click("#bd-send");
  await page.locator("#buddy-drawer .bd-ai p", { hasText: "MOCK_AI_REPLY" }).waitFor();
  assert.ok(await page.locator("#buddy-drawer .bd-ai .ws-badge", { hasText: "AI" }).count() > 0, "AI label");
  await shot(page, "accel", "l6", "buddy-answer", "1366x768");

  // provider failure state renders (backend response stubbed; the real path is covered by pytest)
  await page.route("**/api/buddy-analysis/chats/*/ask", (route) => route.fulfill({ status: 201, contentType: "application/json",
    body: JSON.stringify({ id: "x", status: "PARTIAL", result: { summary: "", ai: { state: "error", label: "AI", reason: "quota exhausted", provider: "ollama" }, analysis: null, symbols: [] } }) }));
  await page.fill("#bd-question", "Again please");
  await page.click("#bd-send");
  await page.locator("#buddy-drawer .ws-state.error", { hasText: "provider failed: quota exhausted" }).waitFor();
  await page.unroute("**/api/buddy-analysis/chats/*/ask");

  // persistence + close + legacy buddy tab
  await page.reload();
  await page.evaluate(() => window.dispatchEvent(new CustomEvent("nexus:buddy-open", { detail: {} })));
  await page.locator("#buddy-drawer .bd-ai p", { hasText: "MOCK_AI_REPLY" }).first().waitFor();
  await assertNoOverflow(page);
  await page.keyboard.press("Escape");
  await page.locator("#buddy-drawer").waitFor({ state: "hidden" });
  await page.goto(`${url}/#buddy`);
  await page.locator("#buddy-question").waitFor({ state: "visible" });
  assert.equal(await page.locator("#buddy-drawer").isHidden(), true, "#buddy stays the legacy tab");
  await page.goto(`${url}/#buddy-drawer`);
  await page.locator("#buddy-drawer.open").waitFor();

  const errors = log.errors.filter((e) => !/Failed to load resource/.test(e));
  assert.deepEqual(errors, [], "console errors");
  const unexpected = log.failedRequests.filter((r) => !/investment\/financials|scanner\/trend-alignment/.test(r) && !/ERR_ABORTED/.test(r));
  assert.deepEqual(unexpected, [], "failed requests");
  console.log("l6 research OK");
} finally {
  await browser?.close();
  await stopServer();
}
