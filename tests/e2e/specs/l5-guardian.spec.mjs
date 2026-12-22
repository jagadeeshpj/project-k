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
const dir = mkdtempSync(join(tmpdir(), "nexus-l5-"));
const db = join(dir, "paper.db");
let browser;
try {
  const url = await startServer({ port: 8775, db });
  // Seed fresh investor-gate PASS verdicts exactly as tests/gate_helpers.seed_pass does, then buy through the real API.
  const symbols = ["INFY", "HDFCBANK", "ICICIBANK"];
  execFileSync(py, ["-I", "-c", `import sys,time;sys.path[:0]=[r'${root}',r'${root}/tests']
from backend.core import INSTRUMENTS, Store
from backend.daily_loss import ist_day
from gate_helpers import seed_pass
now=int(time.time())
day=ist_day(now)
s=Store(r'${db}')
with s.connect() as c:
    for x in ${JSON.stringify(symbols)}:
        p=float(INSTRUMENTS[x]["price"])
        c.execute("INSERT OR REPLACE INTO candle_cache_bars(instrument_key,interval,time,trade_date,open,high,low,close,volume) VALUES(?,?,?,?,?,?,?,?,?)",(x,"1d",now,day,p,p,p,p,100000))
[seed_pass(s,x) for x in ${JSON.stringify(symbols)}]`], { cwd: root });
  for (const symbol of symbols) {
    const r = await fetch(url + "/api/orders", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ symbol, side: "BUY", quantity: 1 }) });
    assert.equal(r.status, 200, `BUY ${symbol}: ${await r.text()}`);
  }
  const hold = await fetch(url + "/api/holdings/recorded", { method: "PUT", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ symbol: "TCS", quantity: 3, average_price: "4000.00", thesis: "Long-term compounder" }) });
  assert.equal(hold.status, 200);

  browser = await chromium.launch({ channel: "msedge" });
  const page = await browser.newPage({ viewport: VIEWPORTS["1366x768"] });
  const log = collectConsole(page);
  await page.goto(url + "/#portfolio/positions");
  const ws = page.locator("#ws-portfolio");
  // paper positions
  await ws.locator("table.ws-table tbody tr").nth(2).waitFor();
  assert.equal(await ws.locator("table.ws-table tbody tr").count(), 3);
  const text = await ws.innerText();
  for (const s of symbols) assert.ok(text.includes(s), `${s} row`);
  assert.ok(text.includes("PAPER MODE"));
  await ws.locator(".pf-sym", { hasText: "INFY" }).click();
  await ws.locator(".gp").waitFor();
  assert.ok((await ws.innerText()).includes("INFY"));
  for (const size of ["1366x768", "1920x1080"]) { await page.setViewportSize(VIEWPORTS[size]); await assertNoOverflow(page); await shot(page, "accel", "l5", "paper", size); }
  // overview (sector concentration + risk limits + collapsed read-only broker snapshot)
  await page.setViewportSize(VIEWPORTS["1366x768"]);
  await page.goto(url + "/#portfolio/real");
  await ws.locator("#pf-broker-details[open]").waitFor();
  await ws.locator("text=No recorded real holdings.").or(ws.locator("text=TCS")).first().waitFor();
  assert.ok((await ws.innerText()).includes("READ-ONLY"));
  assert.ok((await ws.innerText()).includes("Concentration by sector"));
  assert.ok((await ws.innerText()).includes("Per-trade buy cap"));
  assert.ok((await ws.innerText()).includes("Gross exposure"));
  for (const size of ["1366x768", "1920x1080"]) { await page.setViewportSize(VIEWPORTS[size]); await assertNoOverflow(page); await shot(page, "accel", "l5", "real", size); }
  // rotation: backend refusal text is shown verbatim inside collapsed Rotation Intelligence
  await page.setViewportSize(VIEWPORTS["1366x768"]);
  await page.goto(url + "/#portfolio/rotation");
  await ws.locator("#pf-rotation-details[open]").waitFor();
  await ws.locator('#pf-rotation-details input[type="text"]').waitFor();
  await ws.locator('#pf-rotation-details input[type="text"]').fill("TCS");
  await ws.locator('#pf-rotation-details input[type="checkbox"]').check();
  await ws.locator('#pf-rotation-details button[type="submit"]').click();
  await ws.locator(".pf-result.refused").waitFor();
  const refusal = await ws.locator(".pf-result.refused").innerText();
  assert.ok(refusal.includes("Rotation requires an authorized real-data paper session"), refusal);
  for (const size of ["1366x768", "1920x1080"]) { await page.setViewportSize(VIEWPORTS[size]); await assertNoOverflow(page); await shot(page, "accel", "l5", "rotation", size); }
  // polling stops when hidden
  await page.evaluate(() => { location.hash = "#mission"; });
  await page.waitForFunction(() => window.NexusStore?.getWorkspace() === "home");
  let calls = 0;
  page.on("request", (q) => { if (q.url().includes("/api/guardian/")) calls++; });
  await page.waitForTimeout(1500);
  assert.equal(calls, 0, "no guardian requests while hidden");
  // the one deliberate rotation request is refused by the backend (409); the browser logs that as a resource error
  assert.deepEqual(log.errors.filter((e) => !/status of 409/.test(e)), [], "console errors");
  console.log("l5 guardian OK");
} finally {
  await browser?.close();
  await stopServer();
  removeDir(dir);
}
