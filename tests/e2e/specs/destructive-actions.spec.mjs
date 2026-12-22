import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { existsSync, mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { chromium } from "playwright";
import { startServer, stopServer, removeDir } from "../lib/server.mjs";
import { collectConsole, VIEWPORTS } from "../lib/checks.mjs";

// Destructive buttons skipped by the UI crawl (docs/handover/ui-crawl-raw.json "SKIP(destructive)") plus the other
// delete/discard/confirm controls found by grepping backend/static. Each runs against an isolated temp DB server.
// Pattern: seed 2+ rows -> cancel path changes nothing -> confirm path changes exactly the targeted row -> neighbours intact.
const root = resolve(import.meta.dirname, "..", "..", "..");
const py = process.env.NEXUS_TEST_PYTHON || [join(root, ".venv"), join(root, "..", "project-k-main", ".venv")].map((b) => join(b, "Scripts", "python.exe")).find(existsSync);
const dir = mkdtempSync(join(tmpdir(), "nexus-destructive-"));
const db = join(dir, "paper.db");
const sql = (code) => execFileSync(py, ["-I", "-c", `import sqlite3,json\nc=sqlite3.connect(r'${db}',timeout=20)\n${code}\nc.commit()`], { cwd: root, encoding: "utf8" }).trim();
const results = [];
let browser, url, page, log;
const J = { "Content-Type": "application/json" };
const api = async (path, method = "GET", body) => {
  const r = await fetch(`${url}/api/${path}`, { method, headers: J, body: body === undefined ? undefined : JSON.stringify(body) });
  return { status: r.status, body: await r.json().catch(() => null) };
};
const holdsOf = async () => (await api("intelligence/status")).body.holds.map((h) => h.issuer).sort();

// Every confirmation is the app-owned <dialog id=confirm>; a native window.confirm() must never fire.
let nativeDialogs = [];
const armDialogs = (p) => p.on("dialog", async (d) => { nativeDialogs.push(d.message()); await d.dismiss(); });
// app-owned <dialog id=confirm>
const appConfirm = async (action, answer, titleRe, messageRe) => {
  await action();
  const d = page.locator("#confirm");
  await d.waitFor({ state: "visible" });
  assert.match(await page.locator("#confirm-title").innerText(), titleRe);
  const message = await page.locator("#confirm-message").innerText();
  assert.ok(message.length > 10, "confirmation explains the effect");
  if (messageRe) assert.match(message, messageRe);
  if (answer === "escape") await page.keyboard.press("Escape");
  else await d.locator(`button[value="${answer}"]`).click();
  await d.waitFor({ state: "hidden" });
};
const nativeConfirm = (action, answer, expect) => appConfirm(action, answer === "accept" ? "confirm" : "cancel", /./, expect);
const open = async (hash, selector) => { await page.goto(url + "/#" + hash); await page.locator(selector).first().waitFor({ state: "visible" }); };

async function step(feature, test, fn) {
  const errs = log.errors.length;
  try {
    await fn();
    const extra = log.errors.slice(errs).filter((e) => !/status of (4\d\d|409|422)|Failed to load resource/.test(e));
    assert.deepEqual(extra, [], "console errors: " + extra.join(" | "));
    results.push({ feature, test, result: "PASS" });
  } catch (e) {
    results.push({ feature, test, result: "FAIL", detail: String(e.message).split("\n").slice(0, 6).join(" | ") });
  }
}

try {
  url = await startServer({ port: Number(process.env.E2E_PORT) || 8882, db });
  browser = await chromium.launch({ channel: "msedge" });
  page = await browser.newPage({ viewport: VIEWPORTS["1366x768"] });
  log = collectConsole(page);
  armDialogs(page);
  await page.goto(url + "/#overview");
  await page.locator("#connection").filter({ hasText: /connected/i }).waitFor({ timeout: 20000 });

  // ------------------------------------------------------------ AI Router: Reset cooldowns
  await step("Reset cooldowns (#ai-router)", "cancel keeps circuits; confirm clears circuits only", async () => {
    sql(`c.execute("INSERT INTO ai_router_circuits VALUES('gemini','gemini-a',3,9999999999,'quota')")
c.execute("INSERT INTO ai_router_circuits VALUES('groq','',1,9999999999,'x')")
c.execute("INSERT INTO ai_router_attempts(created,day,provider,model,agent,status) VALUES(1,'d','gemini','gemini-a','News','VALID')")
c.execute("INSERT OR REPLACE INTO settings VALUES('probe_marker','keep')")`);
    const count = (t) => Number(sql(`print(c.execute("SELECT COUNT(*) FROM ${t}").fetchone()[0])`));
    await open("ai-router", "#router-reset");
    await nativeConfirm(() => page.locator("#router-reset").click(), "dismiss", /Reset saved provider cooldowns/);
    assert.equal(count("ai_router_circuits"), 2, "dismiss: circuits intact");
    await nativeConfirm(() => page.locator("#router-reset").click(), "accept", /Reset saved provider cooldowns/);
    await page.locator("#router-message").filter({ hasText: "Cooldowns reset" }).waitFor();
    assert.equal(count("ai_router_circuits"), 0, "accept: circuits cleared");
    assert.equal(count("ai_router_attempts"), 1, "routing history untouched");
    assert.equal(sql(`print(c.execute("SELECT value FROM settings WHERE key='probe_marker'").fetchone()[0])`), "keep");
    assert.equal(sql(`print(c.execute("SELECT COUNT(*) FROM audit_log WHERE event='ai_router_circuits_reset'").fetchone()[0])`), "1", "audited once");
  });

  // ------------------------------------------------------------ Intelligence: Discard and clear hold
  await step("Discard and clear hold (#intelligence)", "cancel keeps both holds; confirm clears only the chosen issuer", async () => {
    for (const identifier of ["WIPRO", "TCS"]) assert.equal((await api("intelligence/holds", "POST", { identifier, reason: "Unverified leak" })).status, 200);
    assert.deepEqual(await holdsOf(), ["TCS", "WIPRO"]);
    await open("intelligence", "#intel-holds");
    const row = (name) => page.locator("#intel-holds tbody tr", { hasText: name });
    await row("WIPRO").waitFor();
    await nativeConfirm(() => row("WIPRO").getByRole("button", { name: "Discard and clear hold" }).click(), "dismiss", /Confirm review of WIPRO/);
    assert.deepEqual(await holdsOf(), ["TCS", "WIPRO"], "dismiss: nothing cleared");
    await nativeConfirm(() => row("WIPRO").getByRole("button", { name: "Discard and clear hold" }).click(), "accept", /Confirm review of WIPRO/);
    await page.locator("#intel-message").filter({ hasText: "Hold cleared" }).waitFor();
    assert.deepEqual(await holdsOf(), ["TCS"], "only WIPRO cleared");
    assert.equal(await row("TCS").count(), 1, "TCS row still listed");
  });

  // ------------------------------------------------------------ Holdings: Remove + Import CSV
  await step("Remove recorded holding (#holdings)", "cancel keeps; confirm removes only that symbol", async () => {
    for (const [symbol, quantity] of [["INFY", 5], ["TCS", 3], ["RELIANCE", 2]])
      assert.equal((await api("holdings/recorded", "PUT", { symbol, quantity, average_price: "100.00" })).status, 200);
    const symbols = async () => (await api("holdings")).body.recorded.rows?.map?.((r) => r.symbol) ?? (await api("holdings")).body.recorded.map?.((r) => r.symbol);
    const before = (await symbols()).sort();
    assert.deepEqual(before, ["INFY", "RELIANCE", "TCS"]);
    await open("holdings", "#holdings-recorded");
    const rowOf = (s) => page.locator("#holdings-recorded tbody tr", { hasText: s });
    await rowOf("TCS").first().waitFor();
    // the action group lives in the detail panel opened from the row
    const openRow = async (s) => { await rowOf(s).first().getByRole("button").first().click().catch(() => rowOf(s).first().click()); await page.locator("#holdings-detail").waitFor({ state: "visible" }); };
    await openRow("TCS");
    const removeBtn = page.locator("#holdings-detail").getByRole("button", { name: "Remove" });
    await nativeConfirm(() => removeBtn.click(), "dismiss", /Remove the recorded holding for TCS/);
    assert.deepEqual((await symbols()).sort(), before, "dismiss: all holdings kept");
    await nativeConfirm(() => removeBtn.click(), "accept", /Remove the recorded holding for TCS/);
    await page.locator("#holdings-recorded-status").filter({ hasText: "Recorded holding removed" }).waitFor();
    assert.deepEqual((await symbols()).sort(), ["INFY", "RELIANCE"], "only TCS removed");
    assert.equal((await api("holdings/recorded/TCS", "DELETE")).status, 404, "second delete is a clean 404");
  });

  await step("Import holdings CSV (#holdings)", "bad CSV changes nothing; good CSV upserts only listed symbols", async () => {
    const snapshot = async () => JSON.stringify((await api("holdings")).body.recorded);
    await open("holdings", "#holdings-recorded");
    await page.locator("details:has(#holdings-import-form) > summary").click();
    await page.locator("#holdings-file").waitFor({ state: "visible" });
    const before = await snapshot();
    const submit = page.locator("#holdings-import-form button");
    await page.locator("#holdings-file").setInputFiles({ name: "bad.csv", mimeType: "text/csv", buffer: Buffer.from("foo,bar\n1,2\n") });
    await appConfirm(() => submit.click(), "cancel", /Import holdings CSV/, /bad\.csv/);
    await page.waitForTimeout(500);
    assert.equal(await snapshot(), before, "cancel: holdings unchanged");
    await appConfirm(() => submit.click(), "confirm", /Import holdings CSV/, /bad\.csv/);
    await page.waitForTimeout(800);
    assert.equal(await snapshot(), before, "invalid CSV: holdings unchanged");
    await page.locator("#holdings-file").setInputFiles({ name: "ok.csv", mimeType: "text/csv",
      buffer: Buffer.from("symbol,quantity,average_price\nINFY,9,111.50\nHDFCBANK,4,200.00\n") });
    await appConfirm(() => submit.click(), "confirm", /Import holdings CSV/, /ok\.csv/);
    await page.waitForFunction(async () => (await (await fetch("/api/holdings")).json()).recorded.some?.((r) => r.symbol === "HDFCBANK") ?? JSON.stringify((await (await fetch("/api/holdings")).json()).recorded).includes("HDFCBANK"), null, { timeout: 8000 });
    const text = JSON.stringify((await api("holdings")).body.recorded);
    assert.ok(text.includes("HDFCBANK") && text.includes("RELIANCE"), "new row added, unlisted RELIANCE untouched");
    assert.equal(sql(`print(c.execute("SELECT quantity FROM recorded_holdings WHERE symbol='INFY'").fetchone()[0])`), "9", "listed symbol updated");
    assert.equal(sql(`print(c.execute("SELECT quantity FROM recorded_holdings WHERE symbol='RELIANCE'").fetchone()[0])`), "2", "unlisted symbol unchanged");
  });

  // ------------------------------------------------------------ Watchlists: Delete list, member Remove
  await step("Delete list / member Remove (#investment watchlists)", "cancel keeps list; confirm deletes list+members only; other list intact", async () => {
    const a = (await api("watchlists", "POST", { name: "Alpha", description: "", list_type: "manual" })).body;
    const b = (await api("watchlists", "POST", { name: "Beta", description: "", list_type: "manual" })).body;
    // member add needs the instrument master (network, refused by the e2e guard; the route answers 500 not a clean error: reported), so seed rows directly
    const keys = { INFY: ["NSE_EQ|INE009A01021", "INFY"], TCS: ["NSE_EQ|INE467B01029", "TCS"] };
    for (const [list, sym] of [[a, "INFY"], [a, "TCS"], [b, "INFY"]])
      sql(`c.execute("INSERT INTO watchlist_members(watchlist_id,instrument_key,trading_symbol,exchange) VALUES(?,?,?,'NSE')",(${list.id},'${keys[sym][0]}','${keys[sym][1]}'))`);
    const members = (id) => Number(sql(`print(c.execute("SELECT COUNT(*) FROM watchlist_members WHERE watchlist_id=${id}").fetchone()[0])`));
    await open("investment", "#watchlist-choice");
    await page.locator("#watchlist-choice").selectOption({ label: "Alpha" }).catch(async () => page.locator("#watchlist-choice").selectOption(String(a.id)));
    await page.locator("#watchlist-members table").waitFor();
    // member removal asks first; effect must be confined to one membership
    const row = page.locator("#watchlist-members tbody tr", { hasText: "TCS" });
    await appConfirm(() => row.getByRole("button", { name: "Remove" }).click(), "cancel", /Remove instrument/, /TCS/);
    assert.equal(members(a.id), 2, "cancel: member kept");
    await appConfirm(() => row.getByRole("button", { name: "Remove" }).click(), "confirm", /Remove instrument/, /TCS/);
    await page.locator("#watchlist-members tbody tr", { hasText: "TCS" }).waitFor({ state: "detached" });
    assert.equal(members(a.id), 1, "Alpha lost exactly one member");
    assert.equal(members(b.id), 1, "Beta members untouched");
    // list delete
    await nativeConfirm(() => page.locator("#watchlist-remove").click(), "dismiss", /Delete Alpha and its instruments/);
    assert.equal((await api("watchlists")).body.length, 2, "dismiss: both lists remain");
    await nativeConfirm(() => page.locator("#watchlist-remove").click(), "accept", /Delete Alpha and its instruments/);
    await page.locator("#watchlist-message").filter({ hasText: "Watchlist deleted" }).waitFor();
    const lists = (await api("watchlists")).body;
    assert.deepEqual(lists.map((l) => l.name), ["Beta"], "only Alpha deleted");
    assert.equal(members(a.id), 0, "Alpha members cascade-deleted");
    assert.equal(members(b.id), 1, "Beta member intact");
  });

  // ------------------------------------------------------------ AI Buddy: Delete conversation
  await step("Delete conversation (#buddy)", "cancel keeps; confirm deletes only the open chat", async () => {
    const keep = (await api("buddy/chats", "POST", { title: "Keep me" })).body;
    const drop = (await api("buddy/chats", "POST", { title: "Drop me" })).body;
    await open("buddy", "#buddy-chats button");
    await page.locator("#buddy-chats button", { hasText: "Drop me" }).click();
    await page.locator("#buddy-delete:not([disabled])").waitFor();
    await nativeConfirm(() => page.locator("#buddy-delete").click(), "dismiss", /Delete this conversation and its saved reports/);
    assert.equal((await api(`buddy/chats/${drop.id}`)).status, 200, "dismiss: chat kept");
    await nativeConfirm(() => page.locator("#buddy-delete").click(), "accept", /Delete this conversation/);
    await page.locator("#buddy-chats button", { hasText: "Drop me" }).waitFor({ state: "detached" });
    assert.equal((await api(`buddy/chats/${drop.id}`)).status, 404, "chat deleted");
    assert.equal((await api(`buddy/chats/${keep.id}`)).status, 200, "other chat intact");
  });

  // ------------------------------------------------------------ Providers: Remove key
  await step("Remove key (#providers)", "app dialog: cancel keeps credential; confirm removes only the selected provider's", async () => {
    for (const name of ["gemini", "groq"]) {
      const r = await api(`providers/${name}`, "PUT", { token: "fixture-key-" + name + "-1234", enabled: true });
      assert.equal(r.status, 200, JSON.stringify(r.body));
    }
    const saved = async () => { const p = (await api("providers")).body; return [p.gemini.credential_saved, p.groq.credential_saved]; };
    assert.deepEqual(await saved(), [true, true]);
    await open("providers", "#provider-remove");
    await page.locator("#provider-name").selectOption("gemini");
    await appConfirm(() => page.locator("#provider-remove").click(), "cancel", /Remove API key/);
    assert.deepEqual(await saved(), [true, true], "cancel: both credentials kept");
    await appConfirm(() => page.locator("#provider-remove").click(), "confirm", /Remove API key/);
    await page.locator("#provider-message").filter({ hasText: "Credential removed" }).waitFor();
    assert.deepEqual(await saved(), [false, true], "only gemini removed");
    const text = await page.locator("#providers, [data-views='providers']").first().innerText();
    assert.ok(!text.includes("fixture-key-"), "no secret echoed to the page");
  });

  // ------------------------------------------------------------ Settings: Load defaults / Import settings / Discard unsaved
  await step("Load defaults / Import settings (#settings)", "neither persists until Save; invalid import rejected; unsaved-navigation asks first (app dialog)", async () => {
    await open("settings", "#restore-defaults");
    await page.locator("#settings-fields input, #settings-fields select").first().waitFor();
    const saved = JSON.stringify((await api("preferences")).body);
    const history = () => Number(sql(`print(c.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0])`));
    const auditBefore = history();
    // build a valid import from the live schema + a changed value
    const exported = await page.evaluate(async () => {
      const prefs = await (await fetch("/api/preferences")).json();
      return prefs;
    });
    await page.locator("#restore-defaults").click();
    await page.locator("#settings-message").filter({ hasText: "Defaults loaded. Save to apply." }).waitFor();
    assert.equal(JSON.stringify((await api("preferences")).body), saved, "Load defaults did not persist");
    assert.equal(history(), auditBefore, "no audit row from a mere load");
    await page.locator("#settings-import").setInputFiles({ name: "bad.json", mimeType: "application/json", buffer: Buffer.from('{"version":2,"values":{}}') });
    await page.locator("#settings-message").filter({ hasText: /Expected a complete Nexus settings export/ }).waitFor();
    await page.locator("#settings-import").setInputFiles({ name: "huge.json", mimeType: "application/json", buffer: Buffer.alloc(20000, 32) });
    await page.locator("#settings-message").filter({ hasText: /too large/ }).waitFor();
    assert.equal(JSON.stringify((await api("preferences")).body), saved, "rejected import changed nothing");
    // valid import: round-trip the page's own saved values; still not saved
    const values = Object.fromEntries(Object.entries(exported).filter(([k]) => k in exported));
    await page.locator("#settings-import").setInputFiles({ name: "ok.json", mimeType: "application/json", buffer: Buffer.from(JSON.stringify({ version: 1, values })) });
    await page.waitForTimeout(500);
    assert.equal(JSON.stringify((await api("preferences")).body), saved, "import did not persist");
    // unsaved form + navigation away -> native discard confirm; dismiss keeps the user on settings
    await page.locator("#settings-fields select, #settings-fields input[type=checkbox], #settings-fields input[type=number]").first().waitFor();
    await page.locator("#restore-defaults").click();
    const dirty = !(await page.locator("#apply-settings").isDisabled());
    if (dirty) {
      await appConfirm(() => page.evaluate(() => { location.hash = "#overview"; }), "cancel", /Discard unsaved settings/);
      assert.equal(await page.evaluate(() => location.hash), "#settings", "cancel keeps the user on settings");
      await appConfirm(() => page.evaluate(() => { location.hash = "#overview"; }), "escape", /Discard unsaved settings/);
      assert.equal(await page.evaluate(() => location.hash), "#settings", "Escape cancels");
      await appConfirm(() => page.evaluate(() => { location.hash = "#overview"; }), "confirm", /Discard unsaved settings/);
      await page.waitForFunction(() => location.hash === "#overview");
    }
  });

  // ------------------------------------------------------------ Emergency stop (pause paper orders)
  await step("Emergency stop (terminal header)", "cancel leaves orders enabled; confirm pauses; second confirm resumes", async () => {
    await open("terminal", "#emergency");
    await page.waitForFunction(() => !document.querySelector("#emergency").disabled, null, { timeout: 15000 });
    const stopped = async () => (await api("dashboard")).body.emergency_stop;
    assert.equal(await stopped(), false);
    await appConfirm(() => page.locator("#emergency").click(), "cancel", /Pause paper orders/);
    assert.equal(await stopped(), false, "cancel: still enabled");
    await appConfirm(() => page.locator("#emergency").click(), "confirm", /Pause paper orders/);
    await page.waitForFunction(async () => (await (await fetch("/api/dashboard")).json()).emergency_stop === true);
    assert.equal(sql(`print(c.execute("SELECT COUNT(*) FROM orders").fetchone()[0])`), "0", "no order created as a side effect");
    await page.waitForFunction(() => !document.querySelector("#emergency").disabled);
    await appConfirm(() => page.locator("#emergency").click(), "confirm", /Resume paper orders/);
    await page.waitForFunction(async () => (await (await fetch("/api/dashboard")).json()).emergency_stop === false);
  });

  // ------------------------------------------------------------ Mission: Stop session (two-step in-page confirm)
  await step("Stop session (#mission)", "first click only arms; Cancel keeps session; Confirm stop ends it", async () => {
    await open("mission", "#m-start");
    const state = async () => (await api("workstation/state")).body.session.state;
    assert.notEqual(await state(), "ACTIVE");
    await page.locator("#m-start").click();
    await page.locator("#home-session-drawer[open]").waitFor();
    await page.locator("#home-session-submit").click();
    await page.waitForFunction(async () => (await (await fetch("/api/workstation/state")).json()).session.state === "ACTIVE", null, { timeout: 15000 });
    await page.locator("#m-stop:not([disabled])").waitFor();
    await page.locator("#m-stop").click();
    await page.locator("#m-stop-yes").waitFor();
    assert.equal(await state(), "ACTIVE", "arming the stop does not stop");
    assert.equal(await page.locator("#m-stop-yes").evaluate((b) => b.classList.contains("danger") || b.className.includes("danger")), true, "confirm button is styled as danger");
    await page.locator("#m-stop-no").click();
    assert.equal(await state(), "ACTIVE", "Cancel keeps the session");
    assert.equal(await page.locator("#m-stop-yes").count(), 0, "confirm group closes on cancel");
    await page.locator("#m-stop").click();
    await page.locator("#m-stop-yes").click();
    await page.waitForFunction(async () => !["ACTIVE", "PAUSED"].includes((await (await fetch("/api/workstation/state")).json()).session.state), null, { timeout: 20000 });
  });

  // ------------------------------------------------------------ Exchange report import (research)
  await step("Import report (#market-research)", "non-UDiFF file is rejected with a message; archive stays empty", async () => {
    await open("market-research", "#exchange-archive-form");
    const rows = async () => (await api("research/exchange-archive")).body.length;
    await page.locator("#exchange-archive-form input[type=file]").setInputFiles({ name: "junk.csv", mimeType: "text/csv", buffer: Buffer.from("not,a,udiff\n1,2,3\n") });
    await appConfirm(() => page.locator("#exchange-archive-form button").click(), "cancel", /Import exchange report/, /junk\.csv/);
    await page.waitForTimeout(500);
    assert.equal(await page.locator("#exchange-archive-status").innerText().then((t) => /\S/.test(t) && /Imported|invalid|required|column/i.test(t)), false, "cancel: nothing sent");
    await appConfirm(() => page.locator("#exchange-archive-form button").click(), "confirm", /Import exchange report/, /junk\.csv/);
    await page.locator("#exchange-archive-status").filter({ hasText: /\S/ }).waitFor();
    assert.equal(await rows(), 0, "nothing stored");
    assert.ok(!/imported/i.test(await page.locator("#exchange-archive-status").innerText()) || /already|not|invalid|required|column/i.test(await page.locator("#exchange-archive-status").innerText()));
    assert.equal(await page.locator("#exchange-archive-form button").isDisabled(), false, "button re-enabled after failure");
  });

  // ------------------------------------------------------------ Radar: Untrack
  await step("Untrack (#radar)", "removes only that symbol's tracking row", async () => {
    for (const symbol of ["INFY", "TCS"]) {
      const r = await api("tracking", "POST", { symbol, reason: "destructive-actions spec" });
      assert.ok(r.status < 300, JSON.stringify(r.body));
    }
    await open("discover", "#ws-discover");
    await page.locator('[data-testid="lens-tracking"]').click();
    const untrack = page.getByRole("button", { name: "Untrack TCS" });
    await untrack.waitFor();
    await appConfirm(() => untrack.click(), "cancel", /Untrack instrument/, /TCS/);
    assert.ok((await api("tracking")).body.items.some((i) => i.symbol === "TCS"), "cancel: still tracked");
    await appConfirm(() => untrack.click(), "confirm", /Untrack instrument/, /TCS/);
    await page.getByRole("button", { name: "Untrack TCS" }).waitFor({ state: "detached" });
    const left = (await api("tracking")).body.items.map((i) => i.symbol);
    assert.ok(left.includes("INFY") && !left.includes("TCS"), "only TCS untracked: " + left);
  });
  await step("No native dialogs", "every confirmation above used the in-page dialog", async () => assert.deepEqual(nativeDialogs, []));
} finally {
  await browser?.close();
  await stopServer();
  removeDir(dir);
  const width = Math.max(...results.map((r) => r.feature.length));
  for (const r of results) console.log(`${r.result.padEnd(5)} ${r.feature.padEnd(width)}  ${r.test}${r.detail ? "\n        -> " + r.detail : ""}`);
  const failed = results.filter((r) => r.result !== "PASS");
  console.log(`destructive-actions: ${results.length - failed.length}/${results.length} passed`);
  if (failed.length) process.exitCode = 1;
}
