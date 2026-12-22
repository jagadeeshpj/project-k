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
  await page.goto(`${url}/#ai-research`);
  await page.locator("#rt-symbol").waitFor();
  await page.fill("#rt-symbol", sym);
  await page.press("#rt-symbol", "Enter");

  // overview: real data, provenance tags, gate panel mount
  await page.locator("#ws-ai-research .air-hero").waitFor();
  assert.ok(await page.locator("#ws-ai-research .rt-prov-v").count() > 0, "verified provenance tag");
  await page.locator("#ws-ai-research .gp").first().waitFor();
  assert.ok(await page.locator("#ws-ai-research h3", { hasText: "Reasons supporting" }).count() === 1);
  for (const size of ["1366x768", "1920x1080"]) { await page.setViewportSize(VIEWPORTS[size]); await assertNoOverflow(page); }
  await page.setViewportSize(VIEWPORTS["1366x768"]);
  await shot(page, "accel", "l6", "research-overview", "1366x768");

  for (const view of ["technical", "fundamental", "news-events", "order-flow", "ai-reviews"]) {
    await page.evaluate((v) => { location.hash = `#ai-research/${v}`; }, view);
    await page.locator(`#ws-ai-research .ws-tabs a[aria-current="page"][href$="/${view}"]`).waitFor();
    await page.locator("#ws-ai-research .rt-view").waitFor();
    await page.waitForFunction(() => !document.querySelector("#ws-ai-research .ws-state.loading"));
    await assertNoOverflow(page);
  }
  // Analyse starts a research run through the existing endpoint
  await page.click("#rt-analyse");
  await page.locator("#ws-ai-research .air-status", { hasText: /Research run|Could not start research/ }).waitFor();
  const started = await page.locator(".air-status").innerText();
  assert.match(started, /Research run \S+ started/, started);
  await page.evaluate(() => { location.hash = "#ai-research/ai-reviews"; });
  await page.locator("#ws-ai-research .rt-view").waitFor();

  // financials: no provider data in fixture mode -> honest unavailable state
  await page.evaluate(() => { location.hash = "#ai-research/fundamental"; });
  await page.locator("#ws-ai-research .ws-state.unavailable", { hasText: "Financial statements unavailable" }).waitFor();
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

  // enable the mocked provider AND register its router profile (Buddy drawer routes through ai_router)
  const saved = await page.evaluate(async () => {
    const p = await fetch("/api/providers/ollama", { method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ enabled: true, model: "mock-model" }) });
    if (p.status !== 200) return p.status;
    const cur = await (await fetch("/api/ai-router")).json();
    const settings = cur.settings;
    if (!settings.profiles.some((x) => x.provider === "ollama" && x.model === "mock-model")) {
      settings.profiles.push({ provider: "ollama", model: "mock-model", enabled: true, tier: "free", context_tokens: 100000 });
    }
    const r = await fetch("/api/ai-router", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(settings) });
    return r.status;
  });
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
