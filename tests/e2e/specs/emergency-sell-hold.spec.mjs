import assert from "node:assert/strict";
import { chromium } from "playwright";
import { startServer, stopServer } from "../lib/server.mjs";
import { collectConsole, ALL_VIEWPORTS } from "../lib/checks.mjs";

// Emergency Stop manual Sell/Hold (p1bd-contract): POST /api/orders is mocked (409 then 200), no backend rule involved.
const STOP = { code: "EMERGENCY_STOP_CONFIRM_REQUIRED", message: "Emergency Stop is active. Choose Sell to reduce risk or Hold to keep the position.", symbol: "", quantity: 0, held: 12 };
let browser;
try {
  const url = await startServer({ port: Number(process.env.E2E_PORT) || 8903 });
  browser = await chromium.launch({ channel: "msedge" });
  const page = await browser.newPage({ viewport: ALL_VIEWPORTS["1366x768"] });
  const log = collectConsole(page);
  let posts = [];
  let mode = "stop"; // "stop" = 409 on unconfirmed, "other" = a different 409
  await page.route("**/api/orders", async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    const body = route.request().postDataJSON();
    posts.push(body);
    if (mode === "stop" && !body.emergency_exit_confirmed) {
      return route.fulfill({ status: 409, contentType: "application/json", body: JSON.stringify({ detail: { ...STOP, symbol: body.symbol, quantity: body.quantity } }) });
    }
    if (mode === "other") return route.fulfill({ status: 409, contentType: "application/json", body: JSON.stringify({ detail: "Order already in progress." }) });
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ id: 4242, price: 100 }) });
  });
  await page.goto(url + "/#terminal");
  await page.locator("#connection").filter({ hasText: "Backend stream connected" }).waitFor();
  await page.locator("#watch-rows tr").first().waitFor();
  await page.locator("#side").selectOption("SELL");
  await page.locator("#quantity").fill("3");
  const dialog = page.locator("#confirm");
  const submit = page.locator("#submit-order");
  const startReview = async () => {
    posts = [];
    await submit.focus();
    await page.keyboard.press("Enter");
    await dialog.waitFor({ state: "visible" });
    assert.equal(await page.locator("#confirm-title").innerText(), "Confirm paper order");
    await dialog.locator('button[value="confirm"]').click(); // generic confirm, labels default
    await page.locator("#confirm-title").filter({ hasText: "Emergency Stop" }).waitFor(); // second dialog
  };
  const focusBack = () => page.waitForFunction(() => document.activeElement?.id === "submit-order");

  // 1. Dialog content and labels.
  await startReview();
  const labels = await dialog.locator("button").allInnerTexts();
  assert.deepEqual(labels.map((l) => l.trim()), ["Hold", "Sell"]);
  const message = await page.locator("#confirm-message").innerText();
  assert.match(message, /Emergency Stop is active/);
  assert.match(message, /\b3\b/);
  assert.match(message, /held|hold 12|12/);
  assert.equal(await page.evaluate(() => document.activeElement.textContent), "Hold", "safe default focus is Hold");
  assert.equal(posts.length, 1);

  // 2. Hold click: nothing more is sent.
  await dialog.locator('button[value="cancel"]').click();
  await dialog.waitFor({ state: "hidden" });
  await focusBack();
  await page.waitForTimeout(300);
  assert.equal(posts.length, 1, "Hold sends no second request");

  // 3. Escape = Hold.
  await startReview();
  await page.keyboard.press("Escape");
  await dialog.waitFor({ state: "hidden" });
  await focusBack();
  await page.waitForTimeout(300);
  assert.equal(posts.length, 1, "Escape sends no second request");

  // 4. Sell resends the identical order with the flag, exactly once, and shows the result.
  await startReview();
  await dialog.locator('button[value="confirm"]').click();
  await dialog.waitFor({ state: "hidden" });
  await page.locator("#ticket-message[data-kind='filled']").waitFor();
  assert.match(await page.locator("#ticket-message").innerText(), /Paper fill #4242/);
  assert.equal(posts.length, 2, "Sell sends exactly one more request");
  const { emergency_exit_confirmed, ...rest } = posts[1];
  assert.equal(emergency_exit_confirmed, true);
  assert.deepEqual(rest, posts[0], "resent order is identical apart from the flag");
  await focusBack();

  // 5. Any other 409 keeps today's behaviour: no Sell/Hold dialog, generic message.
  mode = "other";
  posts = [];
  await submit.focus();
  await page.keyboard.press("Enter");
  await dialog.locator('button[value="confirm"]').click();
  await page.locator("#ticket-message[data-kind='blocked']").waitFor();
  assert.equal(await dialog.isVisible(), false);
  assert.equal(posts.length, 1);
  assert.equal((await page.locator("#ticket-message").innerText()).trim(), "Order already in progress.");

  assert.deepEqual(log.errors.filter((e) => !/Failed to load resource/.test(e)), [], "console errors");
  console.log("emergency-sell-hold OK");
} finally {
  await browser?.close();
  await stopServer();
}
