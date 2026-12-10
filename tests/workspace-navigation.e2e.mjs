import assert from "node:assert/strict";
import { chromium } from "playwright";

const base = process.env.NEXUS_VALIDATION_URL;
if (!base) throw new Error("Set NEXUS_VALIDATION_URL to the local verification workstation.");
const browser = await chromium.launch({ channel: "msedge" });
const page = await browser.newPage({ viewport: { width: 1366, height: 768 } });
const errors = [];
const mutations = [];
const activityStreams = new Set();
let peakActivityStreams = 0;
page.on("pageerror", error => errors.push(error.message));
page.on("websocket", socket => {
  if (!socket.url().includes("/api/workstation/stream")) return;
  activityStreams.add(socket);
  peakActivityStreams = Math.max(peakActivityStreams, activityStreams.size);
  socket.on("close", () => activityStreams.delete(socket));
});
await page.route(`${base}/**`, route => {
  if (["GET", "HEAD"].includes(route.request().method())) return route.continue();
  mutations.push(route.request().url());
  return route.abort();
});

async function go(hash, view = hash) {
  await page.evaluate(route => { location.hash = route; }, hash);
  await page.waitForFunction(expected => window.NexusStore?.getPage() === expected, view);
}

try {
  await page.goto(`${base}/#overview`);
  await page.locator("#connection").filter({ hasText: "Backend stream connected" }).waitFor();
  const fixtures = { terminal: "chart", command: "overview", "ai-center": "live", "research-studio": "market-research" };
  const routes = ["overview", "command", "terminal", "chart", "scanner", "session", "ai-center", "live", "monitor", "agents",
    "ai-router", "usage", "research-studio", "market-research", "buddy", "investment", "intelligence", "portfolio",
    "performance", "holdings", "research", "settings", "upstox", "providers", "engine", "intelligence-settings", "risk", "system", "recovery", "notifications"];
  for (const route of routes) {
    await go(route, fixtures[route] ?? route);
    assert.notEqual(await page.locator("h1").innerText(), "Workspace unavailable", route);
  }
  await go("unknown-view", "missing");
  await go("portfolio");
  const blotter = page.getByRole("tab", { name: /Paper Portfolio|Positions & Orders/ });
  const performance = page.getByRole("tab", { name: /Performance/ });
  await blotter.focus();
  await page.keyboard.press("ArrowRight");
  assert(await performance.evaluate(tab => document.activeElement === tab));
  assert.equal(await blotter.getAttribute("aria-selected"), "true");
  await page.keyboard.press("Enter");
  await page.waitForFunction(() => location.hash === "#performance" && NexusStore.getPage() === "performance");
  assert.equal(await performance.getAttribute("aria-selected"), "true");
  assert(await performance.evaluate(tab => document.activeElement === tab));
  await page.locator("#portfolio-reports").waitFor();
  assert.equal(await page.getByRole("tabpanel").getAttribute("aria-labelledby"), await performance.getAttribute("id"));
  await page.goBack();
  await page.waitForFunction(() => NexusStore.getPage() === "portfolio");
  await page.goForward();
  await page.waitForFunction(() => NexusStore.getPage() === "performance");
  await page.reload();
  await page.locator("#portfolio-reports").waitFor();

  const globalSearch = page.locator("#search-open");
  await globalSearch.focus();
  await page.keyboard.press("Control+k");
  await page.locator("#palette[open]").waitFor();
  await page.keyboard.press("Escape");
  await page.locator("#palette[open]").waitFor({ state: "hidden" });
  assert(await globalSearch.evaluate(element => document.activeElement === element));
  await go("ai-center", "live");
  await page.getByText("Live updates connected", { exact: true }).waitFor();
  await page.getByRole("link", { name: "Notification settings" }).click();
  await page.locator("#live-notify-frequency").waitFor();
  await go("research-studio", "market-research");
  await page.locator("#research-form").waitFor();
  await go("ai-center", "live");
  await page.getByText("Live updates connected", { exact: true }).waitFor();
  assert.equal(peakActivityStreams, 1, "Only one activity socket may be active");

  await page.setViewportSize({ width: 1120, height: 340 });
  await go("overview");
  const nav = page.locator("#rail nav");
  await nav.hover();
  const initial = await page.locator("main").evaluate(element => element.scrollTop);
  await page.mouse.wheel(0, 650);
  await page.waitForFunction(() => document.querySelector("#rail nav").scrollTop > 0);
  assert.equal(await page.locator("main").evaluate(element => element.scrollTop), initial);
  await nav.getByRole("link", { name: "Settings" }).click();
  await page.waitForFunction(() => NexusStore.getPage() === "settings");
  await page.setViewportSize({ width: 390, height: 844 });
  await page.locator("#rail-toggle").click();
  await nav.getByRole("link", { name: "Settings" }).waitFor();
  await page.keyboard.press("Escape");
  await nav.waitFor({ state: "hidden" });
  assert.equal(await page.locator("#rail-toggle").getAttribute("aria-expanded"), "false");
  assert(await page.locator("#emergency").isVisible());
  assert.deepEqual(errors, []);
  assert.deepEqual(mutations, []);
  console.log(`${routes.length} registered routes, missing-route recovery, keyboard, history, search focus and independent sidebar scrolling passed`);
} finally {
  await browser.close();
}
