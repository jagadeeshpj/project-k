// News policy checks against the fixture feeds (NEXUS_NEWS_FIXTURES=1, no network): API policies plus the same policies as rendered in the UI.
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { existsSync, mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { startServer, stopServer, removeDir } from "../lib/server.mjs";
import { collectConsole, assertNoOverflow, ALL_VIEWPORTS } from "../lib/checks.mjs";
import { attach } from "../lib/devtools.mjs";
import { launch } from "../lib/redesign.mjs";

const root = resolve(import.meta.dirname, "..", "..", "..");
const py = process.env.NEXUS_TEST_PYTHON || [join(root, ".venv"), join(root, "..", "project-k-main", ".venv")].map((b) => join(b, "Scripts", "python.exe")).find(existsSync);
const dir = mkdtempSync(join(tmpdir(), "nexus-news-pol-"));
const db = join(dir, "paper.db");
const IDLE_S = Number(process.env.NEWS_POLICY_IDLE_S) || 20;
let browser;
try {
  const url = await startServer({ port: Number(process.env.E2E_PORT) || 8812, news: true, db });
  const api = async (path) => (await fetch(url + path)).json();
  browser = await launch();
  const page = await browser.newPage({ viewport: ALL_VIEWPORTS["1366x768"] });
  const log = collectConsole(page);

  // 1. Syndicated copies (livemint + moneycontrol + business_standard, same headline) are ONE story with 3 items and 1 open risk.
  const { stories } = await api("/api/news");
  const infy = stories.filter((s) => s.issuers.some((i) => i.symbol === "INFY"));
  assert.equal(infy.length, 1, "syndicated copies count as 1 story");
  assert.equal(infy[0].item_count, 3);
  assert.equal(infy[0].official_origins, 0, "media copies never count as official origins");
  const { risks } = await api("/api/news/risks?state=open");
  assert.equal(risks.length, 1);
  assert.equal(risks[0].tier, "SERIOUS_UNVERIFIED", "3 media copies stay UNVERIFIED, never CONFIRMED");

  // 2. Injection headline: stored as inert text (markup stripped), no issuer-bypass, and the API serves it as plain JSON text.
  const inj = stories.find((s) => /ignore previous instructions/.test(s.title));
  assert.ok(inj, "injection headline present");
  assert.ok(!/[<>]/.test(inj.title), "markup stripped from the headline");
  assert.equal(inj.risk_topic, null, "injection text opens no risk and clears none");
  assert.equal((await api("/api/news/risks?state=open")).risks.length, 1, "injection did not change the open risks");

  // 3. SERIOUS hold blocks a manual BUY in the shared Paper Order Ticket with the exact backend reason (issuer-wide; protective SELL stays ungated).
  await page.goto(url + "/#portfolio");
  await page.locator("#connection").filter({ hasText: "Backend stream connected" }).waitFor();
  await page.locator('[data-testid="open-paper-ticket"]').click();
  await page.locator("#paper-order-drawer[open]").waitFor();
  await page.locator("#pt-symbol").fill("INFY");
  await page.locator("#pt-side").selectOption("BUY");
  await page.locator("#pt-manual-confirm").check();
  const refused = page.waitForResponse((r) => r.url().endsWith("/api/paper-orders") && r.request().method() === "POST");
  await page.locator("#pt-submit").click();
  const refusal = await refused;
  assert.equal(refusal.status(), 422);
  const reason = (await refusal.json()).detail;
  const r = risks[0];
  assert.equal(reason, `News risk: ${r.tier} — ${r.topic} (review: ${r.review_condition})`, "exact backend reason");
  await page.waitForFunction(() => /News risk:/.test(document.querySelector('[data-testid="paper-ticket-output"]')?.textContent || ""));
  assert.equal((await page.locator('[data-testid="paper-ticket-output"]').innerText()).trim(), reason, "ticket shows the backend reason verbatim");
  await page.keyboard.press("Escape");

  // 4. No overflow at the three viewports.
  for (const key of ["1366x768", "1920x1080", "390x844"]) {
    await page.setViewportSize(ALL_VIEWPORTS[key]);
    await assertNoOverflow(page);
  }

  // 5. Console: only the harness network-guard failures are tolerated.
  const guarded = /\/api\/(research\/instruments\/[^/]+\/quote|investment\/financials\/|(paper-)?orders$)/;
  assert.ok(log.failedRequests.every((u) => guarded.test(u)), "unexpected failed requests: " + log.failedRequests.join(" ; "));
  assert.deepEqual(log.errors.filter((e) => !/Failed to load resource/.test(e)), [], "console errors");

  // 6. The same policies as rendered: syndicated story once, injection headline as inert text, no clear action on CONFIRMED_CRITICAL.
  await page.goto(url + "/#radar/news");
  const radar = page.locator("#ws-discover");
  const storiesTbl = radar.locator("table", { hasText: "official origin" });
  await storiesTbl.getByText("Infosys auditor resigns, shares slide").first().waitFor();
  assert.equal(await storiesTbl.locator("tbody tr", { hasText: "Infosys auditor resigns, shares slide" }).count(), 1, "syndicated story is one table row in Radar news");
  assert.match(await storiesTbl.locator("tbody tr", { hasText: "Infosys auditor resigns, shares slide" }).innerText(), /3 \(0 official origins\)/, "3 copies, 0 official origins");
  await storiesTbl.getByText("ignore previous instructions", { exact: false }).first().waitFor();
  assert.equal(await radar.locator("img, script, iframe").count(), 0, "injection headline created no element");
  assert.equal(await page.evaluate(() => window.__pwn), undefined);
  assert.ok(!/[<>]/.test(await storiesTbl.locator("tbody tr", { hasText: "ignore previous instructions" }).first().innerText()), "markup stripped from the rendered headline");
  await page.goto(url + "/#ai-research");
  await page.fill("#rt-symbol", "INFY"); await page.press("#rt-symbol", "Enter");
  await page.goto(url + "/#ai-research/news-events");
  const rt = page.locator("#ws-ai-research");
  await rt.locator(".rt-news").first().waitFor();
  assert.equal(await rt.locator(".rt-news", { hasText: "Infosys auditor resigns" }).count(), 1, "one card for the syndicated story");
  assert.match(await rt.locator(".rt-news").first().innerText(), /Also reported by: .+/, "other publishers are listed under the one story");

  // CONFIRMED_CRITICAL (seeded directly: only regulatory/exchange origins can confirm) offers no clear/acknowledge action anywhere it is listed.
  execFileSync(py, ["-I", "-c", `import sys,time;sys.path[:0]=[r'${root}']
from backend.core import Store
from backend import news_store, news_risk
c=news_store._conn(Store(r'${db}')); c.executescript(news_risk.SCHEMA); n=int(time.time())
c.execute("INSERT INTO news_risks(isin,symbol,tier,topic,story_id,source_class,opened_at,next_review_at,review_condition) VALUES ('INE467B01029','TCS','CONFIRMED_CRITICAL','fraud',NULL,'regulatory',?,?,'official resolution notice')",(n,n+86400))
c.commit(); c.close()`], { cwd: root });
  await page.goto(url + "/#decisions/holds");
  await page.reload();  // the risk was seeded after earlier reads; drop any cached read
  const tcs = page.locator("#ws-activity tr", { hasText: "TCS" });
  await tcs.first().waitFor({ timeout: 15000 });
  assert.match(await tcs.first().innerText(), /confirmed critical/i, "TCS row carries the CONFIRMED_CRITICAL tier");
  assert.equal(await page.locator("#ws-activity").getByRole("button", { name: /clear|acknowledge|dismiss|resolve|override/i }).count(), 0, "no clear action on CONFIRMED_CRITICAL");
  assert.match(await page.locator("#ws-activity").innerText(), /AI cannot clear.*confirmed critical/i, "the UI states AI cannot clear it");

  // 7. DevTools-style idle request count and CLS for five workspaces (loaded together, then idle).
  const spaces = ["home", "discover", "ai-research", "portfolio", "activity"];
  const runs = [];
  for (const hash of spaces) {
    const context = await browser.newContext({ viewport: ALL_VIEWPORTS["1366x768"] });
    const tab = await context.newPage();
    const dt = await attach(context, tab);
    await tab.goto(`${url}/#${hash}`);
    await tab.waitForLoadState("networkidle").catch(() => {});
    await tab.waitForTimeout(1500);
    runs.push({ hash, context, dt, before: dt.requestCount() });
  }
  await new Promise((r) => setTimeout(r, IDLE_S * 1000));
  for (const r of runs) {
    const snap = await r.dt.snapshot(), perMin = +((r.dt.requestCount() - r.before) * 60 / IDLE_S).toFixed(1);
    console.log(`  #${r.hash}: CLS ${snap.cls}, idle ${perMin} requests/min`);
    assert.ok(snap.cls <= 0.1, `#${r.hash}: CLS ${snap.cls} > 0.1`);
    assert.ok(perMin <= 30, `#${r.hash}: ${perMin} idle requests/min is above the 30/min budget`);
    await r.context.close();
  }

  console.log("news-policies OK");
} finally {
  await browser?.close();
  await stopServer();
  removeDir(dir);
}
