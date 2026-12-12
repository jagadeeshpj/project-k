import assert from "node:assert/strict";
import { chromium } from "playwright";
import { startServer, stopServer } from "../lib/server.mjs";
import { collectConsole, assertNoOverflow, VIEWPORTS } from "../lib/checks.mjs";

// Opt-in demo dataset (testing only): every seeded row is tagged DEMO_SIMULATED; see scripts/demo_seed.py.
let browser;
try {
  const url = await startServer({ port: Number(process.env.E2E_DEMO_PORT) || 8790, demo: true });
  const api = async (p) => (await fetch(url + "/api/" + p)).json();

  // forecast: seeded daily history -> scenarios, labelled as demo data
  const fc = await api("forecast/INFY?horizon=3M");
  assert.equal(fc.status, "ok");
  assert.ok(fc.n_observations >= 252, "enough daily returns");
  assert.equal(fc.data_source, "DEMO_SIMULATED");
  assert.match(fc.label, /^\[DEMO SIMULATED DATA\]/);
  assert.ok(fc.scenarios.bear.price < fc.scenarios.base.price && fc.scenarios.base.price < fc.scenarios.bull.price);

  browser = await chromium.launch({ channel: "msedge" });
  const page = await browser.newPage({ viewport: { width: 1366, height: 768 } });
  const log = collectConsole(page);
  const open = async (id) => {
    await page.goto(url + "/#" + id);
    await page.waitForFunction((x) => !document.querySelector("#ws-" + x)?.hidden, id);
    return page.locator("#ws-" + id);
  };
  const noPlaceholders = async (ws, name) => {
    const text = await ws.innerText();
    assert.ok(!/unavailable/i.test(text) || (await ws.locator("table tbody tr").count()) > 0, `${name} shows only unavailable`);
    return text;
  };

  let ws = await open("mission");
  await ws.locator(".mission-pipeline li").first().waitFor();
  await ws.locator("table tbody tr").first().waitFor();
  const mission = await noPlaceholders(ws, "mission");
  assert.match(mission, /RELIANCE|INFY|ICICIBANK/, "mission lists seeded symbols");
  assert.match(mission, /\[DEMO\]/, "mission feed shows the demo marker");

  ws = await open("radar");
  // radar paints a skeleton first and fills progressively (perf fix), so wait for the seeded rows rather than the first row
  await page.waitForFunction(() => document.querySelectorAll("#ws-radar table tbody tr").length >= 5, null, { timeout: 15000 }).catch(() => {});
  assert.ok((await ws.locator("table tbody tr").count()) >= 5, "radar rows");
  await noPlaceholders(ws, "radar");

  ws = await open("decisions");
  await ws.locator("table tbody tr").first().waitFor();
  assert.ok((await ws.locator("table tbody tr").count()) >= 5, "decision rows");
  assert.match(await ws.innerText(), /BUY/);
  assert.match(await ws.innerText(), /HOLD|REJECT|WAIT/);

  ws = await open("guardian");
  await ws.locator("table.ws-table tbody tr").nth(2).waitFor();
  const guardian = await ws.innerText();
  for (const s of ["INFY", "ICICIBANK", "HDFCBANK"]) assert.ok(guardian.includes(s), `guardian lists ${s}`);
  assert.match(guardian, /BUY · score/, "guardian links the seeded entry decisions");

  // DEMO chip sits beside PAPER MODE: no overflow on a phone
  await page.setViewportSize(VIEWPORTS["390x844"]);
  await page.goto(url + "/#mission");
  await page.locator(".demo-chip").waitFor();
  await assertNoOverflow(page);

  assert.deepEqual(log.errors, [], "console errors " + log.failedRequests.join(" | "));
  console.log("demo-dataset OK");
} finally {
  await browser?.close();
  await stopServer();
}
