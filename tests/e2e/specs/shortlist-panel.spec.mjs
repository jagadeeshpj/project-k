import assert from "node:assert/strict";
import { chromium } from "playwright";
import { startServer, stopServer } from "../lib/server.mjs";
import { collectConsole, assertNoOverflow, VIEWPORTS } from "../lib/checks.mjs";

// Synthetic stub data (test only), shaped like DS §13.
const EVIL = "<img src=x onerror=alert(1)>";
const roles = ["fundamental", "technical", "news", "risk", "valuation"];
const telemetry = {
  pipeline: { stage: "STAGE3", window: "after_market", modes: ["on_demand"], cycle_id: "c1" },
  stage1: { scanned: 120, remaining: 80, universe: 200 },
  data: Object.fromEntries(["bars", "quotes", "fundamentals", "news"].map((k) => [k, { fresh: 1, stale: 2, unavailable: 3 }])),
  tracked: { count: 1, items: [{ symbol: "AAA", reasons: ["user_reason", "news"] }] },
  ai: { current: { research_id: "r1", symbol: "AAA", horizon: "swing", roles: roles.map((role) => ({ role, state: "running" })) } },
  decisions: [{ symbol: "AAA", horizon: "swing", outcome: "MONITOR", reasons: ["needs approvals"] }],
  next: { reassessment_at: "2026-12-12T03:00:00Z", window_at: null, due: [] },
  last_ok: { bars: "2026-12-11T10:00:00Z", quotes: null, features: null, news: null, research: null },
  speed: { instruments_per_s: 12.5, reviews_per_h: null, eta_s: null },
  usage: { upstox: { used: 10, limit: 100 }, ai: { calls: 3, tokens: 1000, usd: 0.1 }, resources: { cpu: 5 } },
  delays: [{ code: "RATE_LIMIT", message: "429 pause", since: "2026-12-11T10:00:00Z" }],
  blocked: [{ symbol: "BBB", horizon: "long_term", reasons: ["investor gate HOLD"] }],
  monitoring: { state: "ACTIVE", gaps: [] },
};
const rows = [
  { rank: 1, symbol: "AAA", name: EVIL, score: 71.2, status: "ENGINE_ELIGIBLE", freshness: "FRESH" },
  { rank: 2, symbol: "CCC", name: "Ccc Ltd", score: null, status: "MONITOR", freshness: "STALE" },
];

let browser;
try {
  const url = await startServer({ port: 8777 });
  browser = await chromium.launch({ channel: "msedge" });
  const page = await browser.newPage({ viewport: VIEWPORTS["1366x768"] });
  const log = collectConsole(page);
  let wakes = 0, down = false, dialogs = 0;
  page.on("dialog", (d) => { dialogs++; d.dismiss(); });
  await page.route("**/api/shortlist/wake", (r) => { wakes++; r.fulfill({ json: { ok: true } }); });
  await page.route("**/api/shortlist/telemetry", (r) => (down ? r.fulfill({ status: 503, body: "x" }) : r.fulfill({ json: telemetry })));
  await page.route("**/api/shortlist?*", (r) => r.fulfill({ json: { revision: 1, rows } }));
  await page.goto(url + "/#settings"); // not #mission: Mission mounts its own shortlist panel (T18)
  await page.evaluate(async () => {
    const root = document.createElement("div");
    root.id = "sl-root";
    document.body.append(root);
    const m = await import("/assets/ws/shortlist-panel.js");
    window.__sl = m.mountShortlistPanel(root, { pollMs: 60000 });
  });
  const scope = page.locator("#sl-root"); // Mission mounts its own panel on "/", so scope to the test mount
  const id = (t) => scope.getByTestId(t);
  await id("shortlist-row").first().waitFor();

  for (const t of ["shortlist-panel", "monitoring-state", "stage", "scan-progress", "next-reassessment", "last-refresh", "usage"]) assert.equal(await id(t).count(), 1, t);
  for (const t of ["tracked-item", "decision-item", "delay-item", "blocked-item"]) assert.equal(await id(t).count(), 1, t);
  for (const r of roles) assert.equal(await id(`ai-role-${r}`).count(), 1, r);
  assert.match(await id("scan-progress").textContent(), /120 scanned, 80 remaining of 200/);
  assert.equal(await scope.locator("[data-testid^=horizon-tab-]").count(), 5);
  assert.ok(!(await id("shortlist-panel").textContent()).match(/\bAll\b/), "no All tab");
  assert.deepEqual(await scope.locator("[data-testid=shortlist-row]").evaluateAll((e) => e.map((x) => x.dataset.freshness)), ["FRESH", "STALE"]);
  assert.ok((await id("shortlist-row").first().textContent()).includes(EVIL), "name shown as text");
  assert.equal(await page.locator("#sl-root img").count(), 0, "no injected element");
  assert.equal(wakes, 1, "wake once");
  assert.equal(await id("backend-down").isVisible(), false);

  for (const size of ["1366x768", "390x844"]) { await page.setViewportSize(VIEWPORTS[size]); await assertNoOverflow(page); }

  down = true;
  await page.evaluate(() => window.__sl.refresh());
  await id("backend-down").waitFor({ state: "visible" });
  assert.match(await id("backend-down").textContent(), /monitoring is inactive/);
  assert.equal(await id("shortlist-row").count(), 2, "last rows kept");
  assert.equal(wakes, 1);
  assert.equal(dialogs, 0, "XSS payload did not run");
  const errs = log.errors.filter((e) => !/503/.test(e));
  assert.deepEqual(errs, [], "console errors");
  console.log("shortlist-panel spec passed");
} finally {
  await browser?.close();
  await stopServer();
}
