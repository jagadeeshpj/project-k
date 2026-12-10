import assert from "node:assert/strict";
import { mkdir, mkdtemp, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { chromium } from "playwright";

const base = process.env.NEXUS_VALIDATION_URL;
const output = process.env.NEXUS_SCREENSHOT_DIRECTORY;
if (!base || !output) throw new Error("Set NEXUS_VALIDATION_URL and NEXUS_SCREENSHOT_DIRECTORY.");

const temp = await mkdtemp(join(tmpdir(), "nexus-viewport-"));
const extension = join(temp, "extension");
await mkdir(extension);
await mkdir(output, { recursive: true });
await writeFile(join(extension, "manifest.json"), JSON.stringify({
  manifest_version: 3, name: "NEXUS browser zoom QA", version: "1.0",
  permissions: ["tabs"], background: { service_worker: "worker.js" },
}));
await writeFile(join(extension, "worker.js"), "chrome.runtime.onInstalled.addListener(() => {});");
const context = await chromium.launchPersistentContext(join(temp, "profile"), {
  channel: "chromium", viewport: null,
  args: [`--disable-extensions-except=${extension}`, `--load-extension=${extension}`],
});

try {
  const worker = context.serviceWorkers()[0] ?? await context.waitForEvent("serviceworker");
  const page = context.pages()[0] ?? await context.newPage();
  const errors = [];
  const mutations = [];
  const views = [];
  page.on("pageerror", error => errors.push(error.message));
  page.on("console", entry => {
    if (entry.type() === "error" || entry.text().includes("WebSocket is closed before")) errors.push(entry.text());
  });
  page.on("response", response => {
    if (response.status() >= 400) errors.push(`${response.status()} ${response.url()}`);
  });
  await page.route(`${base}/**`, route => {
    const request = route.request();
    if (["GET", "HEAD"].includes(request.method())) return route.continue();
    mutations.push(new URL(request.url()).pathname);
    return route.abort();
  });
  await page.goto(`${base}/#overview`);
  await page.locator("#connection").filter({ hasText: "Backend stream connected" }).waitFor();
  await page.evaluate(() => document.fonts.ready);
  const workspaces = [
    ["overview", "overview"], ["terminal", "chart"], ["ai-center", "live"],
    ["research-studio", "market-research"], ["portfolio", "portfolio"], ["settings", "settings"],
  ];
  for (const [width, height] of [[1280, 720], [1366, 768], [1920, 1080]]) {
    await page.setViewportSize({ width, height });
    for (const zoom of [1, 1.25]) {
      const actualZoom = await worker.evaluate(async ({ origin, factor }) => {
        const tab = (await chrome.tabs.query({})).find(item => item.url?.startsWith(origin));
        await chrome.tabs.setZoom(tab.id, factor);
        return chrome.tabs.getZoom(tab.id);
      }, { origin: base, factor: zoom });
      assert.equal(actualZoom, zoom);
      for (const [route, view] of workspaces) {
        await page.evaluate(hash => { location.hash = hash; }, route);
        await page.waitForFunction(wanted => window.NexusStore?.getPage() === wanted, view);
        if (view === "live") await page.getByText("Live updates connected", { exact: true }).waitFor();
        const result = await page.evaluate(() => {
          const root = document.documentElement;
          const main = document.querySelector("main");
          const nav = document.querySelector("#rail nav");
          return {
            innerWidth, innerHeight, pixelRatio: devicePixelRatio,
            rootOverflow: root.scrollWidth - root.clientWidth,
            mainOverflow: main.scrollWidth - main.clientWidth,
            navigationHeight: nav.clientHeight, navigationScrollHeight: nav.scrollHeight,
            marketSession: document.querySelector("#market-session").textContent,
          };
        });
        assert(Math.abs(result.innerWidth - width / zoom) <= 1, "Browser zoom must affect the CSS viewport");
        assert(result.rootOverflow <= 1 && result.mainOverflow <= 1, `Unexpected horizontal overflow in ${route}`);
        assert(await page.locator("#emergency").isVisible());
        const screenshot = `${route}-${width}x${height}-${zoom * 100}.png`;
        await page.screenshot({ path: join(output, screenshot), animations: "disabled" });
        views.push({ route, width, height, zoom: actualZoom, ...result, screenshot });
      }
    }
  }
  await writeFile(join(output, "viewport-results.json"), JSON.stringify({ base, views, errors, mutations }, null, 2));
  assert.deepEqual(errors, []);
  assert.deepEqual(mutations, []);
  console.log(`${views.length} workspace viewports passed with real browser zoom, no overflow, and no console errors`);
} finally {
  await context.close();
}
