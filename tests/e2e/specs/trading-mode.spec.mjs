import assert from "node:assert/strict";
import { chromium } from "playwright";
import { startServer, stopServer } from "../lib/server.mjs";
import { VIEWPORTS } from "../lib/checks.mjs";

// The backend endpoints are built elsewhere: every /api/trading-mode response here is a page.route mock of the contract shape.
const READY = { mode: "PAPER", effective_mode: "PAPER", real_locked: true, lock_reason: "Real orders are not permitted in this build.",
  checks: [{ name: "Build lock", ok: false, detail: "REAL_ORDERS_PERMITTED is False" }, { name: "Emergency Stop", ok: true, detail: "not engaged" }] };
const json = (route, status, body) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });

let browser;
try {
  const url = await startServer({ port: Number(process.env.E2E_TRADING_MODE_PORT || 8843) });
  browser = await chromium.launch({ channel: "msedge" });
  const page = await browser.newPage({ viewport: VIEWPORTS["1366x768"] });
  const puts = [];
  await page.route("**/api/trading-mode", (route) => {
    if (route.request().method() === "PUT") { puts.push(route.request().postDataJSON()); return json(route, 423, { detail: "Real trading is locked: build lock" }); }
    return json(route, 200, READY);
  });
  await page.route("**/assets/ws/broker-config.js", (route) => route.fulfill({ contentType: "text/javascript", body: 'export function mountBrokerConfig(host){ host.textContent = "broker panel stub"; }' }));
  await page.goto(url + "/#settings");
  const sec = page.locator(".mode-sources");
  await sec.getByText("REAL TRADING LOCKED").waitFor();
  await sec.getByText(READY.lock_reason).waitFor();
  assert.equal(await sec.locator(".mode-check").count(), 2);
  assert.equal(await sec.locator('.mode-check[data-ok="true"]').count(), 1);
  await sec.locator(".mode-broker").getByText("broker panel stub").waitFor();

  // REAL request: refused with 423, the refusal text is shown and the mode stays PAPER.
  await sec.getByLabel("REAL").check();
  await sec.getByRole("button", { name: "Request mode" }).click();
  await sec.locator(".mode-msg").filter({ hasText: "Real trading is locked: build lock" }).waitFor();
  assert.deepEqual(puts, [{ mode: "REAL" }]);
  assert.match(await sec.locator(".mode-msg").innerText(), /Mode unchanged/);
  assert.equal(await sec.getByLabel("PAPER").isChecked(), true, "selector reverts to the real backend mode");
  assert.equal(await sec.getByText("Mode set to").count(), 0);

  // Broker module throws: honest fallback.
  const p2 = await browser.newPage();
  await p2.route("**/api/trading-mode", (r) => json(r, 200, READY));
  await p2.route("**/assets/ws/broker-config.js", (r) => r.fulfill({ contentType: "text/javascript", body: 'export function mountBrokerConfig(){ throw new Error("boom"); }' }));
  await p2.goto(url + "/#settings");
  await p2.locator(".mode-broker").getByText("Broker configuration unavailable").waitFor();

  // Missing module and 404 / 500 endpoint: unavailable states.
  for (const status of [404, 500]) {
    const p3 = await browser.newPage();
    await p3.route("**/api/trading-mode", (r) => json(r, status, { detail: "nope" }));
    await p3.route("**/assets/ws/broker-config.js", (r) => r.fulfill({ status: 404, body: "" }));
    await p3.goto(url + "/#settings");
    await p3.locator(".mode-sources").getByText(/Trading mode unavailable/).waitFor();
    assert.equal(await p3.locator(".mode-sources .mode-locked").count(), 0);
    await p3.close();
  }
  const p4 = await browser.newPage();
  await p4.route("**/api/trading-mode", (r) => json(r, 200, READY));
  await p4.route("**/assets/ws/broker-config.js", (r) => r.fulfill({ status: 404, body: "" }));
  await p4.goto(url + "/#settings");
  await p4.locator(".mode-broker").getByText("Broker configuration unavailable").waitFor();
  console.log("trading-mode OK");
} finally {
  await browser?.close();
  await stopServer();
}
