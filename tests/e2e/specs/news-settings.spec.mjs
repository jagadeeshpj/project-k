import assert from "node:assert/strict";
import { chromium } from "playwright";
import { startServer, stopServer } from "../lib/server.mjs";
import { collectConsole, assertNoOverflow, VIEWPORTS } from "../lib/checks.mjs";

let browser;
try {
  const url = await startServer({ port: 8808 });
  browser = await chromium.launch({ channel: "msedge" });
  const page = await browser.newPage({ viewport: VIEWPORTS["1366x768"] });
  const log = collectConsole(page);
  await page.addLocatorHandler(page.locator("#confirm[open]"), (d) => d.locator("button[value=confirm]").click()); // in-page "Discard unsaved settings?" guard
  await page.goto(url + "/#settings");
  const rows = page.locator(".news-row");
  await rows.first().waitFor();
  assert.ok((await rows.count()) >= 1, "a row per source");
  const first = rows.first();
  await first.getByText("UNVERIFIED - not fetched").waitFor();
  for (const size of ["1366x768", "1920x1080"]) { await page.setViewportSize(VIEWPORTS[size]); await assertNoOverflow(page); }

  // Foreign host: the backend refusal is shown verbatim, the field is not silently accepted.
  const src = await first.getAttribute("data-source");
  await first.locator(".news-url").fill("https://evil.example.net/feed.xml");
  await first.getByRole("button", { name: "Save URL" }).click();
  await page.locator(`.news-row[data-source="${src}"] .news-msg`).filter({ hasText: /\S/ }).filter({ hasNotText: /^Working/ }).waitFor();
  const refusal = await page.locator(`.news-row[data-source="${src}"] .news-msg`).textContent();
  assert.ok(!refusal.startsWith("Working"), `backend refusal shown: ${refusal}`);

  // Verify calls the route; e2e server blocks all network, so the honest result is a FAILED status.
  const verified = page.waitForResponse((r) => r.url().includes(`/api/news/sources/${src}/verify`) && r.request().method() === "POST");
  await page.locator(`.news-row[data-source="${src}"]`).getByRole("button", { name: "Check source" }).click();
  assert.equal((await verified).status(), 200);
  await page.locator(`.news-row[data-source="${src}"]`).getByText(/FAILED/).first().waitFor();
  assert.deepEqual(log.errors?.filter?.((e) => !/422|Failed to load resource/.test(String(e))) ?? [], [], "no console errors");
  console.log("news-settings OK");
} finally {
  await browser?.close();
  await stopServer();
}
