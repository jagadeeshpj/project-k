import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { existsSync, mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { chromium } from "playwright";
import { startServer, stopServer, removeDir } from "../lib/server.mjs";
import { collectConsole, assertNoOverflow, VIEWPORTS } from "../lib/checks.mjs";

const root = resolve(import.meta.dirname, "..", "..", "..");
const py = [join(root, ".venv", "Scripts", "python.exe"), join(root, "..", "project-k-main", ".venv", "Scripts", "python.exe")].find(existsSync) || process.env.NEXUS_TEST_PYTHON;
const dir = mkdtempSync(join(tmpdir(), "nexus-n9-"));
const db = join(dir, "paper.db");
let browser;
try {
  const url = await startServer({ port: 8809, db });
  execFileSync(process.env.NEXUS_TEST_PYTHON || py, ["-I", join(root, "tests", "e2e", "specs", "news-mission-decisions-seed.py"), db], { stdio: "pipe" });
  browser = await chromium.launch({ channel: "msedge" });
  const page = await browser.newPage({ viewport: VIEWPORTS["1366x768"] });
  const log = collectConsole(page);
  let newsCalls = 0;
  page.on("request", r => { if (r.url().includes("/api/news/activity")) newsCalls++; });
  // Home (consolidates Mission Control)
  await page.goto(url + "/#home");
  const news = page.locator("#ws-home .news-box");
  await news.locator(".news-list li").first().waitFor();
  const mt = await news.innerText();
  assert.match(mt, /Confirmed critical 1/);
  assert.match(mt, /Serious, unverified 1/);
  assert.match(mt, /Waiting for:/);
  assert.match(mt, /Tracked: Tracking added/);
  assert.match(mt, /AI: CONFIRMED_CRITICAL risk opened/);
  await assertNoOverflow(page);
  await page.setViewportSize(VIEWPORTS["1920x1080"]); await assertNoOverflow(page);
  await page.setViewportSize(VIEWPORTS["1366x768"]);
  // Decision detail: news influence (XSS-safe text rendering, no unsafe hrefs)
  await page.goto(url + "/#decisions");
  const ws = page.locator("#ws-activity");
  await ws.locator("tbody tr.act-row").first().locator("button.act-link").click();
  await ws.getByText("Five Specialist Reviews").first().waitFor();
  const box = ws.locator(".act-sec", { has: page.getByRole("heading", { name: "News influence" }) });
  await box.getByText("Items given to the News specialist").waitFor();
  await box.locator("li").first().waitFor();
  const dt = await box.innerText();
  assert.match(dt, /Downgraded by unverified news\s*yes/);
  assert.match(dt, /Blocked by a news risk\s*yes \(risk #1\)/);
  assert.match(dt, /<img src=x onerror=alert\(1\)>/, "markup shown as text");
  assert.match(dt, /TCS wins large cloud contract/);
  assert.equal(await box.locator("img").count(), 0, "no injected element");
  assert.equal(await ws.locator("a[href^='javascript:']").count(), 0, "unsafe link not rendered");
  await ws.locator(".gp-news").waitFor();
  assert.match(await ws.locator(".gp-news").innerText(), /CONFIRMED CRITICAL/);
  // Holds & Blocks filter
  await page.goto(url + "/#decisions/holds");
  await ws.getByText("News Risks (Confirmed").waitFor();
  await ws.locator(".gp-news tbody tr").first().waitFor();
  const ht = await ws.innerText();
  for (const t of ["CONFIRMED CRITICAL", "SERIOUS, UNVERIFIED", "sources unreachable", "daily review", "exchange filing", "credible media"]) assert.ok(ht.includes(t), `holds show ${t}`);
  const crit = ws.locator(".gp-news tbody tr", { hasText: "CONFIRMED CRITICAL" });
  assert.equal(await crit.locator("button, input, a").count(), 0, "no clear/acknowledge control on CONFIRMED_CRITICAL");
  assert.equal(await ws.locator("button", { hasText: /clear|acknowledge|dismiss/i }).count(), 0, "no clear button anywhere in holds");
  await page.setViewportSize(VIEWPORTS["1920x1080"]); await assertNoOverflow(page);
  await page.setViewportSize(VIEWPORTS["1366x768"]); await assertNoOverflow(page);
  assert.ok(newsCalls >= 1 && newsCalls <= 2, `news polling modest (${newsCalls})`);
  assert.deepEqual(log.errors, [], "console errors");
  console.log("news mission/decisions OK");
} finally {
  await browser?.close();
  await stopServer();
  removeDir(dir);
}
