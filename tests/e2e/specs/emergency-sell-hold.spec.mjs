import assert from "node:assert/strict";
import { chromium } from "playwright";
import { startServer, stopServer } from "../lib/server.mjs";
import { collectConsole, ALL_VIEWPORTS } from "../lib/checks.mjs";

// Emergency Stop manual Sell/Hold on the shared Paper Order Ticket drawer:
// POST /api/paper-orders is mocked (409 EMERGENCY_STOP_CONFIRM_REQUIRED then 200), no backend rule involved.
const STOP = { code: "EMERGENCY_STOP_CONFIRM_REQUIRED", message: "Emergency Stop is active. Choose Sell to reduce risk or Hold to keep the position.", symbol: "", quantity: 0, held: 12 };
let browser;
try {
  const url = await startServer({ port: Number(process.env.E2E_PORT) || 8903 });
  browser = await chromium.launch({ channel: "msedge" });
  const page = await browser.newPage({ viewport: ALL_VIEWPORTS["1366x768"] });
  const log = collectConsole(page);
  let posts = [];
  let mode = "stop"; // "stop" = 409 on unconfirmed, "other" = a different 409
  await page.route("**/api/paper-orders", async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    const body = route.request().postDataJSON();
    posts.push(body);
    if (mode === "stop" && !body.emergency_exit_confirmed) {
      return route.fulfill({ status: 409, contentType: "application/json", body: JSON.stringify({ detail: { ...STOP, symbol: body.symbol, quantity: body.quantity } }) });
    }
    if (mode === "other") return route.fulfill({ status: 409, contentType: "application/json", body: JSON.stringify({ detail: "Order already in progress." }) });
    return route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ id: "4242", state: "FILLED", side: body.side, symbol: body.symbol, quantity: body.quantity, filled_quantity: body.quantity, order_type: body.order_type, fills: [{ price: 100 }] }),
    });
  });

  await page.goto(url + "/#portfolio");
  await page.locator("#connection").filter({ hasText: "Backend stream connected" }).waitFor();
  await page.locator('[data-testid="open-paper-ticket"]').click();
  await page.locator("#paper-order-drawer[open]").waitFor();
  await page.locator("#pt-symbol").fill("INFY");
  await page.locator("#pt-side").selectOption("SELL");
  await page.locator("#pt-qty").fill("3");
  await page.locator("#pt-manual-confirm").check();

  const dialog = page.locator("#confirm");
  const submit = page.locator("#pt-submit");
  const out = page.locator('[data-testid="paper-ticket-output"]');
  const startReview = async () => {
    posts = [];
    if (!(await page.locator("#pt-manual-confirm").isChecked())) await page.locator("#pt-manual-confirm").check();
    await submit.focus();
    await page.keyboard.press("Enter");
    await page.locator("#confirm-title").filter({ hasText: "Emergency Stop" }).waitFor();
  };
  const focusBack = () => page.waitForFunction(() => document.activeElement?.id === "pt-submit");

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

  // 2. Hold click: nothing more is sent, focus returns to #pt-submit.
  await dialog.locator('button[value="cancel"]').click();
  await dialog.waitFor({ state: "hidden" });
  await focusBack();
  await page.waitForTimeout(250);
  assert.equal(posts.length, 1, "Hold sends no second request");
  assert.match(await out.innerText(), /Position held\. No order sent\./);

  // 3. Escape = Hold.
  await startReview();
  await page.keyboard.press("Escape");
  await dialog.waitFor({ state: "hidden" });
  await focusBack();
  await page.waitForTimeout(250);
  assert.equal(posts.length, 1, "Escape sends no second request");

  // 4. Sell resends the identical order with emergency_exit_confirmed: true, exactly once, and shows the result.
  await startReview();
  await dialog.locator('button[value="confirm"]').click();
  await dialog.waitFor({ state: "hidden" });
  await page.waitForFunction(() => /PAPER ORDER FILLED.*SELL 3\/3 INFY/.test(document.querySelector('[data-testid="paper-ticket-output"]')?.textContent || ""));
  assert.equal(posts.length, 2, "Sell sends exactly one more request");
  const { emergency_exit_confirmed, ...rest } = posts[1];
  assert.equal(emergency_exit_confirmed, true);
  assert.deepEqual(rest, posts[0], "resent order is identical apart from the flag");

  // 5. Any other 409 keeps generic behavior: no Sell/Hold dialog, verbatim backend message.
  mode = "other";
  posts = [];
  await page.locator("#pt-manual-confirm").check();
  await submit.click();
  await page.waitForFunction(() => /Order already in progress\./.test(document.querySelector('[data-testid="paper-ticket-output"]')?.textContent || ""));
  assert.equal(await dialog.isVisible(), false);
  assert.equal(posts.length, 1);
  assert.equal((await out.innerText()).trim(), "Order already in progress.");

  assert.deepEqual(log.errors.filter((e) => !/Failed to load resource/.test(e)), [], "console errors");
  console.log("emergency-sell-hold OK");
} finally {
  await browser?.close();
  await stopServer();
}
