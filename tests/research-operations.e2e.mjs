import assert from "node:assert/strict";
import { chromium } from "playwright";

const base = process.env.NEXUS_VALIDATION_URL;
if (!base) throw new Error("Set NEXUS_VALIDATION_URL to the local server using an isolated database.");
const browser = await chromium.launch({ channel: "msedge" });
const context = await browser.newContext({ viewport: { width: 1440, height: 1000 } });
const broadPage = await context.newPage();
const focusPage = await context.newPage();
const errors = [];
for (const page of [broadPage, focusPage]) page.on("pageerror", (error) => errors.push(error.message));
const api = async (path, method = "GET", data) => {
  const result = await context.request.fetch(base + "/api/" + path, { method, data });
  assert(result.ok(), `${method} ${path} returned ${result.status()}`);
  return result.json();
};
const status = (id) => api(`research/sessions?id=${id}`);
const waitFor = async (predicate, description, milliseconds = 45000) => {
  const deadline = Date.now() + milliseconds;
  while (Date.now() < deadline) {
    const result = await predicate();
    if (result) return result;
    await new Promise((resolve) => setTimeout(resolve, 400));
  }
  throw new Error(description);
};
let broad;
let focus;
let queued;
try {
  const account = await api("dashboard");
  broad = (await api("research/sessions", "POST", { mode: "historical_screen", minutes: 5, ai_calls: 0, shortlist: 2 })).research_id;
  await waitFor(async () => (await status(broad)).counts.scanned > 0, "No authenticated broad-scan candles");
  focus = (await api("research/sessions", "POST", { mode: "individual", symbols: ["INFY"], minutes: 6, ai_calls: 5 })).research_id;
  await broadPage.goto(`${base}/?research=${broad}#market-research`);
  await focusPage.goto(`${base}/?research=${focus}#market-research`);
  await focusPage.getByRole("heading", { name: "Market research", exact: true, level: 1 }).waitFor();
  assert.equal((await waitFor(async () => {
    const view = await status(focus);
    return view.counts.scanned === 1 && view;
  }, "Focused analysis did not load authenticated data")).run.settings.symbols[0], "INFY");
  const failure = await waitFor(async () => {
    const view = await status(focus);
    return view.run.state === "FAILED" && view;
  }, "Focused job did not report the expected local eligibility failure");
  assert.equal(failure.counts.ai_failed, 1);
  assert.equal(failure.counts.validated_reviews, 0);
  assert.equal(failure.usage.reduce((sum, item) => sum + item.dispatched, 0), 0);
  assert.equal((await status(broad)).run.state, "RUNNING");
  await focusPage.locator("#research-leaders").getByRole("button", { name: "Findings" }).click();
  await focusPage.locator("#research-findings").getByText(/registered model|external market evidence|local inference|Ollama/i).first().waitFor();
  await focusPage.evaluate(() => scrollTo(0, 0));
  await focusPage.screenshot({ path: "docs/screenshots/research-blocked-provider-1206.png", fullPage: true });

  await broadPage.locator('[data-research-action="pause"]').click();
  await waitFor(async () => (await status(broad)).run.state === "PAUSED", "Broad browser tab did not pause its own run");
  queued = (await api("research/sessions", "POST", { mode: "weekend_holiday", minutes: 8, ai_calls: 0 })).research_id;
  await broadPage.locator('[data-research-action="resume"]').click();
  await waitFor(async () => (await status(broad)).run.state === "QUEUED", "Resumed run did not queue behind the other broad job");
  await api(`research/sessions/${queued}/stop`, "POST");
  await waitFor(async () => (await status(broad)).run.state === "RUNNING", "Remaining broad job was not promoted after cancellation");
  assert.equal((await status(focus)).run.state, "FAILED");

  await focusPage.goto(`${base}/#holdings`);
  await focusPage.getByRole("heading", { name: "My Holdings", exact: true, level: 1 }).waitFor();
  await focusPage.getByText("Import CSV", { exact: true }).click();
  await focusPage.locator("#holdings-file").setInputFiles({ name: "recorded-test.csv", mimeType: "text/csv",
    buffer: Buffer.from("symbol,company,quantity,average_price,thesis\nINFY,QA fixture,2,100.25,Isolated browser fixture\n") });
  await focusPage.getByRole("button", { name: "Import holdings" }).click();
  await focusPage.locator("#holdings-recorded").getByText("QA fixture", { exact: true }).waitFor();
  await focusPage.reload();
  await focusPage.locator("#holdings-recorded").getByText("QA fixture", { exact: true }).waitFor();
  await focusPage.getByRole("button", { name: "View INFY holding details" }).click();
  await focusPage.getByText("Isolated browser fixture", { exact: true }).waitFor();
  await focusPage.screenshot({ path: "docs/screenshots/my-holdings-1206.png", fullPage: true });
  await focusPage.setViewportSize({ width: 390, height: 844 });
  assert(await focusPage.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  await focusPage.screenshot({ path: "docs/screenshots/my-holdings-mobile-1206.png", fullPage: true });
  const updated = await api("dashboard");
  assert.deepEqual(updated.positions, account.positions);
  assert.deepEqual(updated.orders, account.orders);
  assert.deepEqual(errors, []);
  console.log(`Verified two research tabs, queued resumption, authenticated scan (${(await status(broad)).counts.scanned} processed), explicit no-model failure, unchanged paper ledger, and persistent holdings on desktop and mobile.`);
} finally {
  for (const id of [broad, focus, queued]) {
    if (id && ["QUEUED", "RUNNING", "PAUSED"].includes((await status(id)).run.state)) {
      await api(`research/sessions/${id}/stop`, "POST");
    }
  }
  await browser.close();
}
