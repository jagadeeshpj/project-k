import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { existsSync, mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { chromium } from "playwright";
import { startServer, stopServer, removeDir } from "../lib/server.mjs";
import { collectConsole, assertNoOverflow, shot, VIEWPORTS } from "../lib/checks.mjs";

const root = resolve(import.meta.dirname, "..", "..", "..");
const py = process.env.NEXUS_TEST_PYTHON || [join(root, ".venv", "Scripts", "python.exe"), join(root, "..", "project-k-main", ".venv", "Scripts", "python.exe")].find(existsSync);
const dir = mkdtempSync(join(tmpdir(), "nexus-news-buddy-"));
const db = join(dir, "paper.db");

// Fixture news rows (no network): one official positive story, one media fraud story with an open SERIOUS_UNVERIFIED risk.
const seed = `
import sys; sys.path.insert(0, ${JSON.stringify(root)})
from time import time
from backend.core import Store
from backend.news_match import build_index
from backend.news_risk import SCHEMA, open_risk
from backend.news_sources import RawItem
from backend.news_store import store_items
store, now = Store(sys.argv[1]), int(time())
index = build_index({"NSE:INFY": {"name": "Infosys Limited", "isin": "INE009A01021", "exchange": "NSE"}})
store_items(store, "bse_announcements", [RawItem("g1", "Infosys Limited wins contract award", "", "https://www.bseindia.com/a/1", now - 60, {})], index, now=now)
store_items(store, "livemint", [RawItem("g2", "Infosys Limited faces alleged fraud probe <b>x</b>", "", "javascript:alert(1)", now - 30, {})], index, now=now)
with store.connect() as conn: conn.executescript(SCHEMA)
open_risk(store, isin="INE009A01021", symbol="INFY", topic="fraud", story_id=2, source_class="media", now=now)
`;
let browser;
try {
  const url = await startServer({ port: 8811, db });
  execFileSync(py, ["-I", "-c", seed, db], { stdio: "pipe" });
  browser = await chromium.launch({ channel: "msedge" });
  const page = await browser.newPage({ viewport: VIEWPORTS["1366x768"] });
  const log = collectConsole(page);
  await page.goto(url + "/#mission");
  await page.locator("#connection").filter({ hasText: "Backend stream connected" }).waitFor();
  await page.evaluate(() => window.dispatchEvent(new CustomEvent("nexus:buddy-open", { detail: { symbol: "INFY" } })));
  await page.locator("#bd-analyse").click();
  const drawer = page.locator("#buddy-drawer");
  await drawer.locator("#bd-catalysts li").first().waitFor();
  assert.match(await drawer.locator("#bd-catalysts").innerText(), /wins contract award.*verified/s);
  assert.equal(await drawer.locator("#bd-catalysts a[href^='https://www.bseindia.com']").count(), 1, "safe https link rendered");
  const risks = await drawer.locator("#bd-news-risks").innerText();
  assert.match(risks, /SERIOUS_UNVERIFIED/); assert.match(risks, /fraud/);
  const news = drawer.locator("#bd-news");
  assert.equal(await news.locator("li").count(), 2);
  assert.equal(await news.locator("a").count(), 1, "javascript: link is not rendered");
  assert.equal(await news.locator("b").count(), 0, "headline markup stays text");
  assert.match(await news.innerText(), /unverified/);
  assert.equal(await drawer.locator("button", { hasText: /clear|acknowledge/i }).count(), 0, "no clear action for news risks");
  await drawer.locator(".bd-scen").waitFor();
  await shot(page, "news", "news-buddy", "drawer", "1366x768");
  await assertNoOverflow(page);
  await page.setViewportSize(VIEWPORTS["1920x1080"]);
  await assertNoOverflow(page);
  assert.deepEqual(log.errors ?? [], [], "console errors");
  console.log("news-buddy OK");
} finally {
  await browser?.close();
  await stopServer();
  removeDir(dir);
}
