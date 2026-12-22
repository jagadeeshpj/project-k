import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { existsSync, mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { chromium } from "playwright";
import { startServer, stopServer, removeDir } from "../lib/server.mjs";
import { collectConsole, assertNoOverflow, shot, VIEWPORTS } from "../lib/checks.mjs";

const root = resolve(import.meta.dirname, "..", "..", "..");
const py = [join(root, ".venv"), join(root, "..", "project-k-main", ".venv")].map((b) => join(b, "Scripts", "python.exe")).find(existsSync);
const dir = mkdtempSync(join(tmpdir(), "nexus-news10-"));
const db = join(dir, "paper.db");
const EVIL = "<img src=x onerror=window.__pwn=1> Infosys fraud probe report";
let browser;
try {
  const url = await startServer({ port: 8810, db });
  // fixture data only: gate PASS for INFY, then directly seeded news tables (no network, no feeds)
  execFileSync(py, ["-I", "-c", `import sys;sys.path[:0]=[r'${root}',r'${root}/tests']
from backend.core import Store
from gate_helpers import seed_pass
seed_pass(Store(r'${db}'),'INFY')`], { cwd: root });
  const buy = await fetch(url + "/api/orders", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ symbol: "INFY", side: "BUY", quantity: 1 }) });
  assert.equal(buy.status, 200, await buy.text());
  // the news risk is seeded after the BUY, because a CONFIRMED_CRITICAL risk (correctly) blocks new buys
  execFileSync(py, ["-I", "-c", `import sys,time;sys.path[:0]=[r'${root}',r'${root}/tests']
from backend.core import Store
from backend import news_store, news_risk
s=Store(r'${db}')
c=news_store._conn(s); c.executescript(news_risk.SCHEMA); n=int(time.time())
c.execute("INSERT INTO news_stories(id,story_key,title,first_seen,last_seen,category,stance,stance_basis,risk_topic,best_class) VALUES (1,'k1',?,?,?,'legal','negative','fraud keyword','fraud','credible_media')",(${JSON.stringify(EVIL)},n,n))
c.execute("INSERT INTO news_stories(id,story_key,title,first_seen,last_seen,category,stance,stance_basis,risk_topic,best_class) VALUES (2,'k2','TCS wins large deal',?,?,'orders','positive','deal win',NULL,'exchange_filing')",(n,n))
for i,(sid,src,link,cls) in enumerate([(1,'indianexpress','https://www.indianexpress.com/a','credible_media'),(1,'sebi','javascript:alert(1)','regulatory'),(2,'bse_announcements','https://www.bseindia.com/x','exchange_filing')]):
    c.execute("INSERT INTO news_items(story_id,source,guid,title,summary,link,published_at,item_class,retrieved_at) VALUES (?,?,?,?,?,?,?,?,?)",(sid,src,'g%d'%i,'t','',link,n,cls,n))
c.execute("INSERT INTO news_story_issuers VALUES (1,'INFY','INE009A01021')"); c.execute("INSERT INTO news_story_issuers VALUES (2,'TCS','INE467B01029')")
c.execute("INSERT INTO news_risks(isin,symbol,tier,topic,story_id,source_class,opened_at,next_review_at,review_condition) VALUES ('INE009A01021','INFY','CONFIRMED_CRITICAL','fraud',1,'regulatory',?,?,'official resolution notice')",(n,n+86400))
c.commit(); c.close()`], { cwd: root });

  browser = await chromium.launch({ channel: "msedge" });
  const page = await browser.newPage({ viewport: VIEWPORTS["1366x768"] });
  const log = collectConsole(page);
  const sizes = async (name) => { for (const s of ["1366x768", "1920x1080"]) { await page.setViewportSize(VIEWPORTS[s]); await assertNoOverflow(page); await shot(page, "news", "t10", name, s); } await page.setViewportSize(VIEWPORTS["1366x768"]); };

  // Discover: candidates + stories, untrusted text stays text, track from a story
  await page.goto(url + "/#radar/news");
  const radar = page.locator("#ws-discover");
  await radar.getByText("TCS wins large deal").first().waitFor();
  assert.ok((await radar.innerText()).includes("<img src=x onerror"), "markup shown as text");
  assert.equal(await radar.locator("img").count(), 0);
  assert.equal(await page.evaluate(() => window.__pwn), undefined);
  await sizes("radar-news");
  await radar.getByRole("button", { name: "Track TCS" }).click();
  await radar.getByText("Tracked", { exact: false }).first().waitFor({ timeout: 5000 }).catch(() => {});
  const tr = await (await fetch(url + "/api/tracking")).json();
  const t = tr.items.find((i) => i.symbol === "TCS");
  assert.ok(t && t.reason.startsWith("news-triggered:") && t.reason.includes("TCS wins large deal"), "tracked from story");

  // Portfolio: badge + drill-down, no clear/acknowledge action
  await page.goto(url + "/#portfolio/positions");
  const g = page.locator("#ws-portfolio");
  await g.getByText("Confirmed critical").first().waitFor();
  await g.locator(".pf-sym", { hasText: "INFY" }).click();
  await g.getByText("official resolution notice").waitFor();
  assert.equal(await g.getByRole("button", { name: /clear|acknowledge|dismiss/i }).count(), 0, "no clear action");
  await sizes("guardian");

  // AI Research: News & Events tab
  await page.goto(url + "/#ai-research");
  await page.fill("#rt-symbol", "INFY"); await page.press("#rt-symbol", "Enter");
  await page.goto(url + "/#ai-research/news-events");
  const rt = page.locator("#ws-ai-research");
  await rt.getByText("fraud probe report").waitFor();
  const txt = await rt.innerText();
  assert.ok(txt.includes("Also reported by") && txt.includes("fraud keyword") && txt.includes("Confirmed critical"));
  const hrefs = await rt.locator("a[target=_blank]").evaluateAll((a) => a.map((x) => x.href));
  assert.ok(hrefs.length && hrefs.every((x) => /^https?:/.test(x)), `only http(s) links: ${hrefs}`);
  assert.equal(await rt.getByRole("button", { name: /clear|acknowledge|dismiss/i }).count(), 0);
  await sizes("research-news");

  assert.deepEqual(log.errors, [], "console errors: " + JSON.stringify(log.failedRequests));
  console.log("news-radar-guardian-research: ok");
} finally {
  await browser?.close();
  await stopServer();
  removeDir(dir);
}
