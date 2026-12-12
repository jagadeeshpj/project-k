import assert from "node:assert/strict";
import { mkdtemp, mkdir } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { execFile, spawn } from "node:child_process";
import { createServer } from "node:net";
import { setTimeout as delay } from "node:timers/promises";
import { chromium } from "playwright";

const browser = await chromium.launch({ channel: "msedge" });
const live = process.env.NEXUS_SCREENSHOT_URL || "http://127.0.0.1:8001";
const directory = process.env.NEXUS_SCREENSHOT_DIRECTORY || "docs/screenshots";
let server;
let isolatedDatabase;

async function isolatedServer() {
  const reserver = createServer();
  await new Promise((resolve, reject) => reserver.once("error", reject).listen(0, "127.0.0.1", resolve));
  const { port } = reserver.address();
  await new Promise((resolve) => reserver.close(resolve));
  if (!isolatedDatabase) isolatedDatabase = join(await mkdtemp(join(tmpdir(), "nexus-e2e-")), "paper.db");
  const python = process.env.NEXUS_TEST_PYTHON || join(".venv", "Scripts", "python.exe");
  server = spawn(python, ["-m", "uvicorn", "backend.app:app", "--host", "127.0.0.1", "--port", String(port), "--no-access-log"], {
    env: { ...process.env, NEXUS_DATABASE_PATH: isolatedDatabase, NEXUS_MARKET_MODE: "fixture" }, windowsHide: true,
  });
  let failure;
  let logs = "";
  server.stderr.setEncoding("utf8");
  server.stderr.on("data", (chunk) => { logs = (logs + chunk).slice(-3500); });
  server.on("error", (error) => { failure = error; });
  const url = "http://127.0.0.1:" + port;
  const deadline = Date.now() + 30000;
  while (Date.now() < deadline) {
    if (failure) throw failure;
    if (server.exitCode !== null) throw new Error("Isolated server exited before readiness\n" + logs);
    const response = await fetch(url + "/api/health", { signal: AbortSignal.timeout(1000) }).catch(() => null);
    if (response?.ok) return url;
    await delay(200);
  }
  throw new Error("Isolated server did not start\n" + logs);
}

async function seedPassVerdict(symbol) {
  // A manual BUY with no investor verdict is refused by design; record a fresh PASS as the engine would.
  const python = process.env.NEXUS_TEST_PYTHON || join(".venv", "Scripts", "python.exe");
  const code = "import sqlite3,sys,time\nfrom backend.investor_gate import record_verdict\n"
    + "c=sqlite3.connect(sys.argv[1])\n"
    + "record_verdict(c,symbol=sys.argv[2],issuer=None,result={'verdict':'PASS','data_state':'FRESH','reasons':[],'flags':[],'warnings':[]},"
    + "original_reviews={},forced=None,threshold_days=135,now=int(time.time()))\nc.commit()";
  await new Promise((resolve, reject) => execFile(python, ["-c", code, isolatedDatabase, symbol], { windowsHide: true },
    (error, _out, stderr) => (error ? reject(new Error(stderr || error.message)) : resolve())));
}

async function stopIsolatedServer() {
  if (!server?.pid || server.exitCode !== null || server.signalCode !== null) return;
  const stopped = new Promise((resolve) => server.once("exit", resolve));
  if (process.platform === "win32") {
    await new Promise((resolve) => execFile("taskkill.exe", ["/PID", String(server.pid), "/T", "/F"], { windowsHide: true }, (error) => {
      if (error && server.exitCode === null) server.kill();
      resolve();
    }));
  } else server.kill();
  await stopped;
}

async function workspace(page, hash) {
  const link = page.locator(`#rail nav a[href="#${hash}"]`);
  if (!(await link.isVisible())) await page.locator("#rail-toggle").click();
  await link.click();
  await page.waitForFunction(name => window.NexusStore?.getWorkspace() === name, hash);
}
async function legacy(page, hash) {
  await page.evaluate(value => { location.hash = value; }, hash);
  await page.waitForFunction(value => location.hash === "#" + value && window.NexusStore?.getPage() === value, hash);
}
async function ready(page, url, marketBars = true) {
  await page.goto(url);
  await page.locator("#connection").filter({ hasText: "Backend stream connected" }).waitFor();
  assert.equal(await page.locator("#rail .rail-primary a").count(), 8);
  await workspace(page, "terminal");
  await page.locator("#chart canvas").first().waitFor();
  if (marketBars) await page.locator("#ohlc").filter({ hasText: "O " }).waitFor({ state: "attached" });
}

try {
  await mkdir(directory, { recursive: true });
  for (const [width, height] of [[1366, 768], [1920, 1080], [2560, 1440], [390, 844]]) {
    const page = await browser.newPage({ viewport: { width, height } });
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));
    await ready(page, live, false);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true, "viewport overflow");
    const rect = await page.locator("#chart").boundingBox();
    assert(rect.width > 280 && rect.height >= 250, "visible chart dimensions");
    assert.equal(await page.locator("#page-title").textContent(), "Trading Terminal");
    await workspace(page, "overview");
    assert.equal(await page.locator("#page-title").textContent(), "Overview");
    await page.screenshot({ path: join(directory, "command-" + width + "x" + height + ".png") });
    if (width === 1366) {
      await workspace(page, "settings");
      await page.getByRole("tab", { name: "System, Recovery & Preferences" }).click();
      await page.locator("#settings-fields [name=theme]").waitFor();
      await page.screenshot({ path: join(directory, "configuration-1366x768.png") });
      await page.keyboard.press("Control+k");
      await page.locator("#palette[open]").waitFor();
      await page.screenshot({ path: join(directory, "command-palette-1366x768.png") });
      await page.keyboard.press("Escape");
      await page.locator("#palette[open]").waitFor({ state: "hidden" });
      await page.goto(live + "/?capture=upstox#upstox");
      await page.locator("#upstox-status").filter({ hasText: "Market permissions" }).waitFor();
      assert.equal(await page.locator("#upstox-token").inputValue(), "");
      await page.getByRole("button", { name: "Show token" }).click();
      assert.equal(await page.locator("#upstox-token").getAttribute("type"), "text");
      await page.getByRole("button", { name: "Hide token" }).click();
      await page.screenshot({ path: join(directory, "upstox-1366x768.png") });
      await page.getByRole("tab", { name: "AI Providers & Engine" }).click();
      await page.locator("#provider-status").filter({ hasText: "Daily tokens" }).waitFor();
      await page.locator("#engine-status").filter({ hasText: "Protection worker heartbeat" }).waitFor();
      await page.screenshot({ path: join(directory, "engine-1366x768.png") });
      await page.getByRole("link", { name: "Open AI Router" }).click();
      await page.locator("#router-mode-pill").filter({ hasText: /FREE ONLY|BALANCED|BEST QUALITY/ }).waitFor();
      await page.locator("#router-mode-pill").scrollIntoViewIfNeeded();
      await page.screenshot({ path: join(directory, "ai-router-1366x768.png") });
    }
    await workspace(page, "research-studio");
    await page.getByRole("tab", { name: "Corporate Intelligence" }).click();
    await page.locator("#intel-sources table").waitFor();
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true, "intel viewport overflow");
    await page.screenshot({ path: join(directory, "intelligence-" + width + "x" + height + ".png") });
    if (width === 1366) {
      await page.getByRole("link", { name: "Source settings", exact: true }).click();
      await page.locator("#intel-providers input").first().waitFor();
      await page.screenshot({ path: join(directory, "intelligence-settings-1366x768.png") });
    }
    await workspace(page, "terminal");
    await page.getByRole("tab", { name: "Session Controls" }).click();
    await page.locator("#sessions-state").filter({ hasText: /^IDLE$/ }).waitFor();
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true, "session viewport overflow");
    await page.screenshot({ path: join(directory, "session-" + width + "x" + height + ".png") });
    if (width === 1366 || width === 390) {
      await workspace(page, "ai-center");
      await page.locator("#live-link").filter({ hasText: "Live updates connected" }).waitFor();
      await page.locator("#live-cash").filter({ hasText: "₹" }).waitFor();
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true, "activity viewport overflow");
      await page.screenshot({ path: join(directory, "activity-" + width + "x" + height + ".png") });
      if (width === 1366) {
        const popupPromise = page.waitForEvent("popup");
        await page.locator("#live-open-monitor").click();
        const popup = await popupPromise;
        await popup.locator("#live-link").filter({ hasText: "Live updates connected" }).waitFor();
        assert.equal(await popup.locator("#live-agent-table").isVisible(), false);
        await popup.screenshot({ path: join(directory, "compact-monitor.png") });
        await popup.close();
      }
    }
    if (width === 1366) {
      await page.locator('#rail a[href="#settings"]').click();
      await page.getByRole("tab", { name: "System, Recovery & Preferences" }).click();
      await page.locator("#recovery-diagnostics").filter({ hasText: "Database size" }).waitFor();
      await page.screenshot({ path: join(directory, "recovery-1366x768.png") });
      await workspace(page, "ai-center");
      await page.getByRole("tab", { name: "AI Router & Usage" }).click();
      await page.locator("#usage-results").filter({ hasText: "No session AI requests" }).waitFor();
    }
    assert.deepEqual(errors, []);
    if (width === 1366 || width === 390) {
      await workspace(page, "research-studio");
      await page.locator("#research-form").waitFor();
      await page.locator("#research-state").filter({ hasText: /Idle|Queued|Running|Paused|Completed|Stopped|Cancelled|Interrupted|Expired|Blocked|Failed|Partial/ }).waitFor();
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true, "research page viewport overflow");
      await page.screenshot({ path: join(directory, "research-" + width + "x" + height + ".png") });
    }
    console.log("Rendered and captured " + width + "x" + height);
    await page.close();
  }

  if (!process.env.NEXUS_SCREENSHOTS_ONLY) {
    const test = await isolatedServer();
    assert.notEqual(test, live, "Mutating checks require an isolated server and database");
    const page = await browser.newPage({ viewport: { width: 1366, height: 768 } });
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));
    await ready(page, test);
    await page.getByRole("button", { name: "ICICIBANK · NSE", exact: true }).click();
    await page.locator("#instrument").filter({ hasText: "ICICIBANK" }).waitFor();
    await page.locator("#chart-investor").filter({ hasText: "Investor analysis" }).waitFor({ state: "visible" });
    const priceResponse = page.waitForResponse((response) => /candles\/ICICIBANK\?interval=1m$/.test(response.url()));
    await page.getByRole("button", { name: "1m", exact: true }).click();
    assert((await priceResponse).ok());
    await page.locator("#chart-type").selectOption("area");
    await page.locator("#chart-tools-drawer summary").click();
    await page.locator("#chart-study").selectOption("MACD");
    await page.locator("#candle-source").filter({ hasText: "Simulation fixture" }).waitFor();
    await page.getByRole("button", { name: "SMA 20" }).click();
    assert.equal(await page.locator("#sma").getAttribute("aria-pressed"), "true");
    await page.locator("#watch-search").fill("Infosys");
    assert.equal(await page.locator("#watch-rows tr").count(), 1);
    const download = page.waitForEvent("download");
    await page.getByRole("button", { name: "CSV" }).click();
    assert.equal((await download).suggestedFilename(), "nexus-simulator-watchlist.csv");
    await page.getByRole("button", { name: "Review paper order" }).click();
    await page.getByRole("button", { name: "Confirm", exact: true }).click();
    await page.locator("#ticket-message").filter({ hasText: /Investor gate:.*No investor analysis on record/ }).waitFor();
    await seedPassVerdict("ICICIBANK");
    await page.getByRole("button", { name: "Review paper order" }).click();
    await page.getByRole("button", { name: "Confirm", exact: true }).click();
    await page.locator("#ticket-message").filter({ hasText: "Paper fill" }).waitFor();
    await page.locator("#position-count").filter({ hasText: /^1$/ }).waitFor({ state: "attached" });
    await page.locator("#side").selectOption("SELL");
    await page.getByRole("button", { name: "Review paper order" }).click();
    await page.getByRole("button", { name: "Confirm", exact: true }).click();
    await page.locator("#records").filter({ hasText: "No open paper positions" }).waitFor();
    await page.getByRole("button", { name: "Fills", exact: true }).click();
    assert.equal(await page.locator("#records tbody tr").count(), 2);
    await workspace(page, "portfolio");
    await page.getByRole("tab", { name: "Performance & Stress" }).click();
    await page.getByRole("button", { name: "Update performance" }).click();
    await page.locator("#mirror-summary").filter({ hasText: "Closed positions" }).waitFor();
    assert.equal(await page.locator("#mirror-fills tbody tr").count(), 2);
    await page.getByRole("tab", { name: "Performance & Stress" }).click();
    const journal = page.waitForEvent("download");
    await page.locator("#journal-download").click();
    assert.match((await journal).suggestedFilename(), /^nexus-journal-\d{6}\.csv$/);
    await page.getByRole("button", { name: "Run stress test" }).click();
    await page.locator("#stress-summary").filter({ hasText: "Stressed equity" }).waitFor();
    await page.getByText("Entry times and historical what-if analysis").click();
    await page.locator("#mirror-windows table").waitFor();
    await page.locator("#portfolio-reports").evaluate((element) => element.scrollIntoView({ block: "start" }));
    await page.screenshot({ path: join(directory, "portfolio-reports-1366x768.png") });
    await workspace(page, "terminal");
    if (!(await page.locator("#marker-fills").isVisible())) await page.locator("#chart-tools-drawer summary").click();
    const markers = await (await page.request.get(test + "/api/candles/ICICIBANK/markers")).json();
    assert.deepEqual(markers.map((row) => row.type), ["buy", "sell"]);
    await page.locator("#marker-fills").uncheck();
    await page.locator("#marker-fills").check();
    await page.route("**/api/scanner/trend-alignment?*", (route) => {
      const empty = { state: "INSUFFICIENT_DATA" };
      const frames = { weekly: empty, daily: empty, hourly: empty };
      return route.fulfill({ json: { overall: "INSUFFICIENT_DATA", nifty: frames, stock: frames, sector: frames,
        trade_direction_suggested: "WAIT", data_warnings: ["Insufficient completed candles in this browser fixture."] } });
    });
    await page.getByRole("button", { name: "Check trend" }).click();
    await page.locator("#trend-reading").filter({ hasText: "Need more data" }).waitFor();
    await workspace(page, "overview");
    await page.getByRole("button", { name: "Emergency stop", exact: true }).click();
    await page.getByRole("button", { name: "Confirm", exact: true }).click();
    await page.getByRole("button", { name: "Resume orders", exact: true }).waitFor();
    assert(await page.locator("#submit-order").isDisabled());
    await page.keyboard.press("Control+k");
    await page.locator("#palette-search").fill("Agent review");
    await page.locator("#palette-workspaces").getByRole("link", { name: "Agent review" }).click();
    await page.getByRole("button", { name: "Run review" }).click();
    await page.locator(".decision-head").filter({ hasText: "HOLD" }).waitFor();
    assert.equal(await page.locator(".agent-row").count(), 5);
    await workspace(page, "settings");
    await page.locator('[name=theme]').selectOption("light");
    await page.locator('[name=density]').selectOption("compact");
    await page.getByRole("button", { name: "Save & apply" }).click();
    await page.locator("#settings-message").filter({ hasText: "Saved and applied" }).waitFor();
    await page.reload();
    await page.locator('#settings-fields [name=theme]').waitFor();
    assert.equal(await page.locator("html").getAttribute("data-theme"), "light");
    assert.equal(await page.locator("html").getAttribute("data-density"), "compact");
    await page.getByText("Configuration history", { exact: true }).click();
    await page.getByRole("button", { name: "Load prior values" }).click();
    await page.getByRole("button", { name: "Save & apply" }).click();
    await page.locator("#settings-message").filter({ hasText: "Saved and applied" }).waitFor();
    assert.equal(await page.locator("html").getAttribute("data-theme"), "dark");
    await legacy(page, "research");
    await page.getByRole("button", { name: "Run backtest" }).click();
    await page.locator("#backtest-chart canvas").first().waitFor();
    assert((await page.locator("#backtest-summary").textContent()).includes("SIMULATED"));
    assert((await page.locator("#backtest-summary").textContent()).includes("Buy-and-hold return"));
    await page.screenshot({ path: join(directory, "backtest-1366x768.png") });
    await legacy(page, "investment");
    await page.locator("#watchlist-edit [name=name]").fill("Browser research");
    await page.getByRole("button", { name: "Create watchlist" }).click();
    await page.locator("#watchlist-message").filter({ hasText: "Watchlist saved" }).waitFor();
    await page.reload();
    await page.locator("#watchlist-choice").selectOption({ label: "Browser research (0)" });
    await page.locator("#watchlist-member-form").waitFor();
    await page.setViewportSize({ width: 390, height: 844 });
    await page.locator("#watchlists-panel").evaluate((element) => element.scrollIntoView({ block: "start" }));
    await page.screenshot({ path: join(directory, "watchlists-390x844.png") });
    await page.setViewportSize({ width: 1366, height: 768 });
    await page.locator("#investment-pe-entry").fill("20");
    await page.locator("#investment-pe-exit").fill("20");
    await page.locator("#investment-eps-growth").fill("10");
    await page.getByRole("button", { name: "Calculate scenario" }).click();
    await page.locator("#investment-scenario-results").filter({ hasText: "33.1%" }).waitFor();
    await legacy(page, "intelligence");
    await page.locator("#intel-sources table").waitFor();
    await page.getByText("Add a public reference", { exact: true }).click();
    await page.locator("#intel-reference-symbol").fill("INFY");
    await page.locator("#intel-reference-title").fill("Example disclosure for isolated browser test");
    await page.locator("#intel-reference-url").fill("https://example.org/public-statement");
    await page.locator("#intel-reference-attest").check();
    await page.getByRole("button", { name: "Record reference", exact: true }).click();
    await page.locator("#intel-detail").filter({ hasText: "Operator-attested only" }).waitFor();
    await page.locator("#intel-issuer").fill("INFY");
    await page.getByRole("button", { name: "Flag and block new automated entries" }).click();
    await page.locator("#intel-holds").filter({ hasText: "Unverified leak" }).waitFor();
    await page.getByRole("button", { name: "Discard and clear hold" }).click();
    await page.locator("#confirm button[value=confirm]").click();
    await page.locator("#intel-holds").filter({ hasText: "No active information compliance holds" }).waitFor();
    await page.getByRole("link", { name: "Source settings", exact: true }).click();
    await page.locator("#intel-providers input").first().waitFor();
    await page.locator("#intel-interval_minutes").fill("60");
    await page.locator("#intel-save").click();
    await page.locator("#intel-settings-message").filter({ hasText: "Settings saved" }).waitFor();
    await legacy(page, "providers");
    await page.getByRole("link", { name: "Open AI Router" }).click();
    await page.locator("#router-mode-pill").filter({ hasText: "FREE ONLY" }).waitFor();
    await page.locator("#router-provider").selectOption("gemini");
    await page.locator("#router-model").fill("gemini-browser-test");
    await page.getByRole("button", { name: "Save model" }).click();
    await page.locator("#router-models").filter({ hasText: "gemini-browser-test" }).waitFor();
    await page.getByRole("button", { name: "Move Google Gemini down" }).click();
    await page.getByRole("button", { name: "Save routing policy" }).click();
    await page.locator("#router-message").filter({ hasText: "Routing policy saved" }).waitFor();
    await legacy(page, "live");
    await page.locator("#live-link").filter({ hasText: "Live updates connected" }).waitFor();
    await page.getByRole("button", { name: "Open paper fill" }).first().click();
    await page.locator("#live-decision").filter({ hasText: "Paper fill" }).waitFor();
    await page.keyboard.press("Escape");
    await page.getByRole("link", { name: "Notification settings" }).click();
    await page.locator("#live-notify-dnd").check();
    await page.locator("#live-notifications").getByRole("button", { name: "Save preferences" }).click();
    await page.locator("#notification-message").filter({ hasText: "Notification preferences saved" }).waitFor();
    await legacy(page, "live");
    await page.locator("#live-read").click();
    await page.locator("#live-unread").filter({ hasText: /^0 unread$/ }).waitFor();
    // Research is held while Emergency Stop is active; release it for this segment, re-engage after.
    await page.request.post(test + "/api/emergency-stop", { data: { active: false } });
    await legacy(page, "market-research");
    await page.locator("#research-mode").selectOption("individual");
    await page.locator("#research-symbols").fill("INFY");
    await page.locator("#research-calls").fill("0");
    await page.locator("#research-start").click();
    await page.locator("#research-state").filter({ hasText: /^Running$/ }).waitFor();
    await page.locator('[data-research-action="pause"]').click();
    await page.locator("#research-state").filter({ hasText: /^Paused$/ }).waitFor();
    await page.locator('[data-research-action="resume"]').click();
    await page.locator("#research-state").filter({ hasText: /^Running$/ }).waitFor();
    await page.locator('[data-research-action="stop"]').click();
    await page.locator("#research-state").filter({ hasText: /^Stopped$/ }).waitFor();
    assert.equal((await page.request.get(test + "/api/sessions").then((response) => response.json())).active, null);
    await page.request.post(test + "/api/emergency-stop", { data: { active: true } });
    await legacy(page, "session");
    await page.locator("#sessions-state").filter({ hasText: /^IDLE$/ }).waitFor();
    await page.locator("#session-duration").selectOption("15");
    await page.locator("#sessions-start").click();
    await page.locator("#sessions-state").filter({ hasText: /^ACTIVE$/ }).waitFor();
    await page.locator('[data-session-action="pause"]').click();
    await page.locator("#sessions-state").filter({ hasText: /^PAUSED$/ }).waitFor();
    await page.locator('[data-session-action="resume"]').click();
    await page.locator("#sessions-state").filter({ hasText: /^ACTIVE$/ }).waitFor();
    const sessionRead = () => fetch(test + "/api/sessions").then((response) => response.json());
    const before = (await sessionRead()).active.ends;
    const extended = page.waitForResponse((response) => response.url().endsWith("/action") && response.request().method() === "POST");
    await page.locator('[data-session-action="extend"]').click();
    assert((await extended).ok());
    assert.equal((await sessionRead()).active.ends, before + 1800);
    await page.locator("#sessions-end").click();
    await page.locator("#confirm button[value=confirm]").click();
    await page.locator("#sessions-ready").filter({ hasText: /^READY$/ }).waitFor();
    await legacy(page, "live");
    await page.locator("#live-json").waitFor();
    const reportResponse = await page.request.get(new URL(await page.locator("#live-json").getAttribute("href"), test).href);
    assert.deepEqual((await reportResponse.json()).state, "ENDED");
    assert.match((await page.request.get(new URL(await page.locator("#live-csv").getAttribute("href"), test).href)).headers()["content-type"], /text\/csv/);
    await legacy(page, "recovery");
    await page.getByRole("button", { name: "Verify isolated restore" }).first().click();
    await page.locator("#recovery-message").filter({ hasText: "Verified isolated copy" }).waitFor();
    await legacy(page, "session");
    await page.waitForFunction(() => document.querySelector("#session-winddown_minutes").value === "10");
    await page.locator("#sessions-start").click();
    await page.locator("#sessions-state").filter({ hasText: /^ACTIVE$/ }).waitFor();
    await page.close();
    assert.equal((await sessionRead()).active.state, "ACTIVE");
    await stopIsolatedServer();
    const restarted = await isolatedServer();
    const [account, config] = await Promise.all([
      fetch(restarted + "/api/dashboard").then((response) => response.json()),
      fetch(restarted + "/api/preferences/history").then((response) => response.json()),
    ]);
    assert.equal(account.orders.length, 2);
    assert.equal(account.cash, 9999.04);
    assert.equal(account.emergency_stop, true);
    assert(config.length >= 2);
    const intel = await fetch(restarted + "/api/intelligence/settings").then((response) => response.json());
    assert.equal(intel.values.interval_minutes, 60);
    const lifecycle = await fetch(restarted + "/api/sessions").then((response) => response.json());
    assert.equal(lifecycle.active, null);
    assert.deepEqual(lifecycle.recent.map((item) => item.state), ["INTERRUPTED", "ENDED"]);
    const routing = await fetch(restarted + "/api/ai-router").then((response) => response.json());
    assert.equal(routing.settings.priority[0], "groq");
    assert.equal(routing.settings.profiles[0].model, "gemini-browser-test");
    const activities = await fetch(restarted + "/api/workstation/state").then((response) => response.json());
    const notifications = await fetch(restarted + "/api/workstation/events").then((response) => response.json());
    assert.equal(activities.notifications.do_not_disturb, true);
    assert.equal(activities.research.run.state, "STOPPED");
    assert.equal(notifications.events.filter((event) => event.type === "PAPER_ORDER_FILLED").length, 2);
    assert.deepEqual(errors, []);
    console.log("Passed browser workflows: chart, paper fills, settings, backtest, Live AI Activity, notification preferences, session exports, backup restore and process restart.");
  }
} finally {
  await browser.close();
  await stopIsolatedServer();
}
