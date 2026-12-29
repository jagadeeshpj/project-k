// Handover QA: every AI activity / decision the UI shows traces to a DB row, tracking persists across a graceful restart,
// the restart records an APP_CLOSED gap and adds no duplicate orders/outcomes/decisions. Fixture server only (demo + news +
// shortlist fixtures, temp DB, mock AI, no network). Run: node tests/e2e/run.mjs tests/e2e/specs/handover-provenance.spec.mjs
import assert from "node:assert/strict";
import { mkdtempSync } from "node:fs";
import { DatabaseSync } from "node:sqlite";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { startServer, stopServer, removeDir } from "../lib/server.mjs";
import { ALL_VIEWPORTS } from "../lib/checks.mjs";
import { launch } from "../lib/redesign.mjs";

const PORT = Number(process.env.E2E_PORT) || 8844;
const dir = mkdtempSync(join(tmpdir(), "nexus-handover-"));
const db = join(dir, "paper.db");
const opts = { port: PORT, db, demo: true, news: true, shortlist: true,
  env: { NEXUS_FIXTURE_SYMBOLS: "1500", NEXUS_FIXTURE_SESSIONS: "140", NEXUS_FIXTURE_CHUNK: "100", NEXUS_FIXTURE_POLL_S: "3" } };
let browser, url;

const get = async (path) => (await fetch(url + path)).json();
const json = (method, body) => ({ method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
async function until(what, fn, { timeout = 120000, every = 500 } = {}) {
  const end = Date.now() + timeout;
  while (Date.now() < end) { const v = await fn(); if (v) return v; await delay(every); }
  throw new Error(`timed out waiting for ${what}`);
}
function sql(query, ...args) {  // read-only, a fresh handle per query so the server's writes are visible
  // query_only, not readOnly: a readOnly handle that closes last cannot truncate the WAL (SQLITE_IOERR_TRUNCATE)
  // Windows: node:sqlite and the Python server sharing one WAL DB sporadically give SQLITE_IOERR; retry the read
  for (let attempt = 0; ; attempt++) {
    const c = new DatabaseSync(db, { timeout: 10000 });
    try { c.exec("PRAGMA query_only=ON"); return c.prepare(query).all(...args); }
    catch (e) { if (attempt >= 5 || !/disk I\/O/.test(e.message)) throw e; Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 300); }
    finally { c.close(); }
  }
}
const counts = () => Object.fromEntries(["orders", "decisions", "shortlist_outcomes", "investor_gate_verdicts", "news_risks"]
  .map((t) => [t, sql(`SELECT COUNT(*) AS n FROM ${t}`)[0].n]));
const traced = [];  // {ui, row} one entry per UI item traced to its DB row
const trace = (ui, rows, what) => { assert.equal(rows.length, 1, `${what}: exactly one DB row for UI item "${ui}"`); traced.push({ ui, what, row: rows[0] }); };

try {
  url = await startServer(opts);
  await until("shortlist decisions", async () => (await get("/api/shortlist/telemetry")).decisions?.length >= 3, { timeout: 180000 });
  assert.equal((await fetch(url + "/api/tracking", json("POST", { symbol: "RELIANCE", reason: "handover persistence check" }))).status, 201);

  browser = await launch();
  const page = await (await browser.newContext({ viewport: ALL_VIEWPORTS["1366x768"] })).newPage();

  // 1. Home: shortlist panel (inside collapsed System Details) decisions (telemetry.decisions -> shortlist_outcomes) and saved rows (-> shortlist_published)
  const telemetry = page.waitForResponse((r) => r.url().endsWith("/api/shortlist/telemetry") && r.ok());
  await page.goto(url + "/#home");
  await page.locator("#home-system-details > summary").click();
  const panel = page.locator("#ws-home [data-testid=shortlist-panel]");
  await panel.locator("[data-testid=decision-item]").first().waitFor({ timeout: 30000 });
  const t = await (await telemetry).json();
  const items = await panel.locator("[data-testid=decision-item]").allInnerTexts();
  for (const d of t.decisions.slice(0, 4)) {
    assert.ok(items.some((x) => x.startsWith(d.symbol)), `decision ${d.symbol} rendered`);
    trace(`${d.symbol} ${d.horizon} ${d.outcome}`, sql("SELECT * FROM shortlist_outcomes WHERE symbol=? AND horizon=? AND fingerprint=? AND status=? AND decided_at=?",
      d.symbol, d.horizon, d.evidence.fingerprint, d.outcome, d.decided_at), "shortlist decision -> shortlist_outcomes");
  }
  await panel.locator("[data-testid=shortlist-row]").first().waitFor({ timeout: 90000 });  // home.js POLL_MS is 20s; leave >1 poll cycle for Stage-3 publication
  const rows = await panel.locator("[data-testid=shortlist-row]").evaluateAll((e) => e.slice(0, 3).map((r) => r.innerText));
  const { rows: published } = await get("/api/shortlist?horizon=intraday");
  for (const r of published.slice(0, 2)) {
    assert.ok(rows.some((x) => x.includes(r.symbol)), `shortlist row ${r.symbol} rendered`);
    trace(`${r.symbol} rank ${r.rank}`, sql("SELECT * FROM shortlist_published WHERE horizon=? AND symbol=? AND cycle_id=?", r.horizon, r.symbol, r.cycle_id),
      "shortlist row -> shortlist_published");
  }

  // 2. Home news activity (news/activity -> workstation_events type news) and open risks (-> news_risks)
  const news = page.locator("#ws-home .news-box");
  await news.locator("li").first().waitFor({ timeout: 30000 });
  const newsText = await news.innerText();
  const activity = (await get("/api/news/activity")).events;
  for (const e of activity.filter((x) => x.step === "risk" || x.step === "found").slice(0, 2)) {
    trace(`news ${e.step} ${e.symbol}`, sql("SELECT * FROM workstation_events WHERE id=? AND type='news' AND message=?", e.id, e.message),
      "news activity -> workstation_events");
  }
  assert.match(newsText, /INFY/, "INFY news activity rendered");
  for (const r of (await get("/api/news/risks?state=open")).risks.slice(0, 1)) {
    trace(`risk ${r.tier} ${r.symbol}`, sql("SELECT * FROM news_risks WHERE id=? AND tier=? AND story_id IS ?", r.id, r.tier, r.story_id), "news risk -> news_risks");
  }

  // 3. Activity workspace (legacy #decisions): table rows (decision-centre/list -> decisions; gate column -> investor_gate_verdicts)
  const list = page.waitForResponse((r) => r.url().endsWith("/api/decision-centre/list") && r.ok());
  await page.goto(url + "/#activity");
  const dc = await (await list).json();
  await page.locator("#ws-activity table.ws-table tbody tr").first().waitFor({ timeout: 30000 });
  const dcRows = await page.locator("#ws-activity table.ws-table tbody tr").allInnerTexts();
  for (const d of dc.slice(0, 3)) {
    assert.ok(dcRows.some((x) => x.includes(d.symbol) && x.includes(d.action)), `decision row ${d.symbol} ${d.action} rendered`);
    trace(`decision #${d.id} ${d.symbol} ${d.action}`, sql("SELECT id,symbol,action FROM decisions WHERE id=? AND symbol=? AND action=?", d.id, d.symbol, d.action),
      "decision row -> decisions");
  }
  assert.ok(traced.length >= 10, `at least 10 UI items traced (got ${traced.length})`);

  // 4. Graceful stop + restart on the same DB: APP_CLOSED gap, tracking kept, no duplicate orders/outcomes/decisions.
  await fetch(url + "/api/emergency-stop", json("POST", { active: true }));  // freeze new shortlist work so counts are comparable
  await until("cycle idle", async () => (await get("/api/shortlist/telemetry")).monitoring.state === "EMERGENCY_STOP");
  await delay(4000);
  const before = counts();
  await fetch(url + "/__e2e/shutdown", { method: "POST" });
  await until("server exit", async () => !(await fetch(url + "/api/health", { signal: AbortSignal.timeout(500) }).catch(() => null))?.ok, { timeout: 60000 });
  await stopServer();
  url = await startServer({ ...opts, demo: false });  // demo_seed refuses a DB it already seeded (scripts/demo_seed.py:152)
  const gaps = await until("APP_CLOSED gap", async () => { const g = (await get("/api/shortlist/gaps")).gaps; return g?.length ? g : null; }, { timeout: 30000 });
  assert.equal(gaps[0].kind, "APP_CLOSED");
  assert.equal(sql("SELECT COUNT(*) AS n FROM shortlist_gaps WHERE kind='APP_CLOSED'")[0].n, 1, "one gap row");
  const tracked = (await get("/api/tracking")).items.find((i) => i.symbol === "RELIANCE");
  assert.equal(tracked?.reason, "handover persistence check", "tracked symbol survived the restart");
  await delay(4000);
  // demo/news seeding is idempotent on a reused DB only if it adds nothing: compare the tables the restart could duplicate
  const after = counts();
  assert.deepEqual(after, before, "restart adds no orders, decisions, outcomes, verdicts or risks");
  assert.equal(sql("SELECT COUNT(*) AS n FROM (SELECT symbol,horizon,fingerprint FROM shortlist_research GROUP BY 1,2,3 HAVING COUNT(*)>1)")[0].n, 0, "no duplicate research rows");
  await fetch(url + "/api/emergency-stop", json("POST", { active: false }));

  for (const x of traced) console.log(`  traced: ${x.what}: ${x.ui}`);
  console.log("handover-provenance OK", JSON.stringify({ traced: traced.length, before, after, gap: gaps[0] }));
} finally {
  await browser?.close();
  await stopServer();
  removeDir(dir);
}
