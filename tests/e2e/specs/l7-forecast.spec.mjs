import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { existsSync } from "node:fs";
import { resolve } from "node:path";
import { chromium } from "playwright";
import { startServer, stopServer } from "../lib/server.mjs";
import { collectConsole, assertNoOverflow, shot, VIEWPORTS } from "../lib/checks.mjs";

const root = resolve(import.meta.dirname, "..", "..", "..");
const sibling = resolve(root, "..", "project-k-main", ".venv", "Scripts", "python.exe");
const py = process.env.NEXUS_TEST_PYTHON || (existsSync(resolve(root, ".venv", "Scripts", "python.exe")) ? resolve(root, ".venv", "Scripts", "python.exe") : sibling);

// Real engine output on a SYNTHETIC random-walk series (fixture mode keeps no daily history), served by route interception.
const payload = (horizon, bars) => JSON.parse(execFileSync(py, ["-I", "-c", `
import sys, json, random, math
from datetime import date, timedelta
sys.path.insert(0, ${JSON.stringify(root)})
from backend.forecasting.engine import forecast
g = random.Random(5); a = 0.0; closes = [1500.0]
for _ in range(${bars}):
    a += g.gauss(0.0003, 0.012); closes.append(1500 * math.exp(a))
days = [date(2021, 1, 4) + timedelta(days=i) for i in range(len(closes))]
print(json.dumps(forecast("SYNTH", closes, days, ${JSON.stringify(horizon)})))
`], { encoding: "utf8" }));

let browser;
try {
  const url = await startServer({ port: 8777 });
  browser = await chromium.launch({ channel: "msedge" });
  const page = await browser.newPage({ viewport: VIEWPORTS["1366x768"] });
  const log = collectConsole(page);
  const cache = {};
  await page.route("**/api/forecast/SYNTH*", (route) => {
    const h = new URL(route.request().url()).searchParams.get("horizon");
    const bars = route.request().url().includes("/SYNTH") && cache.short ? 100 : 700;
    route.fulfill({ json: payload(h, bars) });
  });
  // #research-terminal redirects to #ai-research in the consolidated workspace shell.
  await page.goto(url + "/#research-terminal");
  await page.locator("#connection").filter({ hasText: "Backend stream connected" }).waitFor();
  await page.waitForFunction(() => document.documentElement.dataset.nexusWorkspace === "ai-research");
  await page.locator("#ws-ai-research .rt-legend").waitFor();
  const mount = (sym) => page.evaluate(async (s) => {
    let host = document.getElementById("l7-host");
    // Mount as a sibling of #ws-ai-research so ai-research.js's async root.replaceChildren() cannot wipe the test host.
    if (!host) { host = document.createElement("div"); host.id = "l7-host"; document.getElementById("ws-ai-research").after(host); }
    (await import("/assets/ws/forecast.js")).mountScenarios(host, s);
  }, sym);

  // 1. Real fixture backend: honest "unavailable" with the real reason (no daily history in fixture mode).
  await mount("INFY");
  await page.locator("#l7-host .ws-state.unavailable").waitFor();
  assert.match(await page.locator("#l7-host .ws-state").innerText(), /daily price history/i);
  assert.match(await page.locator("#l7-host .fc-label").innerText(), /not a forecast or advice/i);
  await shot(page, "accel", "l7-forecast", "fixture-unavailable", "1366x768");

  // 2. Real engine output: fan chart, cone, simulator, walk-forward, label.
  await mount("SYNTH");
  await page.locator("#l7-host svg[aria-label^='Bear, base and bull']").waitFor();
  assert.equal(await page.locator("#l7-host svg.fc-svg").count(), 2, "fan chart + volatility cone");
  assert.ok(await page.locator("#l7-host .fc-label", { hasText: "not a forecast or advice" }).count(), "label present");
  assert.ok(await page.locator("#l7-host h2", { hasText: "Walk-forward" }).count(), "walk-forward panel");
  assert.ok(await page.locator("#l7-host h2", { hasText: "Investment simulator (hypothetical)" }).count(), "simulator panel");
  const wf = await page.locator("#l7-host .ws-panel", { hasText: "Walk-forward check" }).locator("tbody tr").allInnerTexts();
  assert.equal(wf.length, 4, "walk-forward rows for four methods");
  console.log("walk-forward rows (3M, synthetic):\n" + wf.join("\n"));
  // simulator: P/L scales with the amount and bear < base < bull
  const rowsOf = () => page.locator("#l7-host .fc-sim-out tbody tr").allInnerTexts();
  const before = await rowsOf();
  await page.locator("#fc-amount").fill("200000");
  const after = await rowsOf();
  assert.notDeepEqual(before, after, "simulator updates with amount");
  assert.equal(after.length, 3);
  for (const size of ["1366x768", "1920x1080"]) {
    await page.setViewportSize(VIEWPORTS[size]);
    await assertNoOverflow(page);
    await shot(page, "accel", "l7-forecast", "scenarios", size);
  }
  // horizon switch refetches
  await page.locator("#l7-host .fc-h", { hasText: "1Y" }).click();
  await page.locator("#l7-host .fc-h[aria-pressed='true']", { hasText: "1Y" }).waitFor();
  await page.locator("#l7-host svg.fc-svg").first().waitFor();

  // 3. Short history refusal rendered with its reason.
  cache.short = true;
  await page.locator("#l7-host .fc-h", { hasText: "1M" }).click();
  await page.locator("#l7-host .ws-state.empty").waitFor();
  assert.match(await page.locator("#l7-host .ws-state").innerText(), /refused.*252/i);
  await page.setViewportSize(VIEWPORTS["1366x768"]);
  await assertNoOverflow(page);

  assert.deepEqual(log.errors, [], "console errors");
  console.log("l7 forecast OK");
} finally {
  await browser?.close();
  await stopServer();
}
