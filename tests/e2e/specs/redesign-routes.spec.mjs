// L10 QA: routes. 8 workspaces + sub-views are SPA navigations (no reload, WebSocket kept), 31 legacy hashes resolve, back/forward work.
import assert from "node:assert/strict";
import { startServer, stopServer } from "../lib/server.mjs";
import { PORT, WORKSPACES, LEGACY_HASHES, checker, launch, newPage, setHash, settle, assertContent, containerOf } from "../lib/redesign.mjs";

const qa = checker("redesign-routes");
let browser;
try {
  const url = await startServer({ port: PORT });
  browser = await launch();
  const { page } = await newPage(browser, "1366x768");
  const sockets = [];
  let loads = 0;
  page.on("websocket", (ws) => sockets.push(ws));
  page.on("load", () => loads++);
  await page.goto(url + "/#mission");
  await page.locator("#connection").filter({ hasText: "Backend stream connected" }).waitFor({ timeout: 15000 });
  await settle(page, "mission");
  await page.evaluate(() => { window.__qaMarker = "alive"; });
  const snap = () => page.evaluate(() => ({ marker: window.__qaMarker, theme: document.documentElement.dataset.theme, path: location.pathname + location.search, conn: document.querySelector("#connection")?.textContent.trim() }));
  const base = await snap();
  const stream = sockets.find((s) => /\/api\/stream/.test(s.url()));
  await qa.check("baseline: stream WebSocket opened once", async () => { assert.ok(stream, "no /api/stream websocket seen"); assert.equal(sockets.length, 1); });

  // Visible container for a route: right workspace id, right #ws-* shown, every other .ws hidden.
  async function assertRoute(cfg, hash) {
    const r = await page.evaluate(({ ids, containers }) => {
      const vis = (e) => !!e && !e.hidden && e.getClientRects().length > 0;
      const have = containers.find((c) => document.getElementById(c));
      const others = [...document.querySelectorAll("section.ws")].filter((e) => e.id !== have && vis(e)).map((e) => e.id);
      return { ws: document.documentElement.dataset.nexusWorkspace, have, shown: have ? vis(document.getElementById(have)) : null, others, hash: location.hash, title: document.getElementById("page-title").textContent };
    }, cfg);
    assert.ok(cfg.ids.includes(r.ws), `workspace ${r.ws} not in ${cfg.ids}`);
    if (r.have) assert.ok(r.shown, `#${r.have} not visible`);
    assert.deepEqual(r.others, [], "other workspace sections visible");
    assert.notEqual(r.title, "Workspace unavailable");
  }

  for (const cfg of WORKSPACES) {
    // Sub-views of a workspace whose #ws-* section is not built yet resolve to "missing" in the router: that is the lane's work, so "content".
    const built = (await containerOf(page, cfg)) !== null;
    for (const hash of [cfg.hash, ...cfg.subs.map((s) => `${cfg.hash}/${s}`)]) {
      await qa.check(`route #${hash} shows the right container`, async () => { await setHash(page, hash); await assertRoute(cfg, hash); }, { kind: built || hash === cfg.hash ? "structural" : "content" });
    }
    await qa.check(`#${cfg.hash} has real content`, async () => { await setHash(page, cfg.hash); await assertContent(page, cfg); }, { kind: "content" });
  }

  await qa.check("no reload, state kept, WebSocket still the same open socket after all workspace navigations", async () => {
    assert.deepEqual(await snap(), base, "page state changed");
    assert.equal(loads, 1, "page loaded more than once");
    assert.equal(sockets.length, 1, "a new WebSocket was opened");
    assert.equal(stream.isClosed(), false, "WebSocket closed");
  });

  for (const old of LEGACY_HASHES) {
    await qa.check(`legacy hash #${old || "(empty)"} resolves to a visible view`, async () => {
      if (old) await setHash(page, old); else { await page.evaluate(() => history.pushState(null, "", location.pathname)); await page.evaluate(() => dispatchEvent(new HashChangeEvent("hashchange"))); await page.waitForTimeout(400); }
      const r = await page.evaluate(() => {
        const vis = (e) => !e.hidden && e.getClientRects().length > 0;
        const root = document.getElementById("workspace-content");
        const shown = [...root.querySelectorAll("[data-views]")].filter((e) => vis(e) && !e.dataset.views.split(" ").includes("missing") && e.getClientRects()[0].height > 0);
        return { view: document.documentElement.dataset.nexusView, title: document.getElementById("page-title").textContent, shown: shown.length, missing: vis(root.querySelector('[data-views="missing"]')), text: root.innerText };
      });
      assert.ok(r.view !== "missing" && !r.missing && r.title !== "Workspace unavailable", `unavailable panel shown (view=${r.view})`);
      assert.ok(r.shown > 0, "no visible view container");
      if (old === "research") assert.match(r.text, /backtest/i, "#research no longer shows Backtest");
    });
  }

  await qa.check("legacy navigation also kept the WebSocket and did not reload", async () => {
    assert.equal(loads, 1, "reloaded");
    // legacy views may open their own feeds; the app stream must still be the single original socket
    assert.equal(sockets.filter((s) => /\/api\/stream/.test(s.url())).length, 1, "app stream socket reopened: " + sockets.map((s) => s.url()).join(", "));
    assert.equal(stream.isClosed(), false);
  });

  await qa.check("back and forward move between workspaces", async () => {
    await setHash(page, "mission"); await setHash(page, "radar"); await setHash(page, "decisions");
    const ws = () => page.evaluate(() => document.documentElement.dataset.nexusWorkspace);
    await page.goBack(); await settle(page, "radar"); assert.equal(await ws(), "discover");
    await page.goBack(); await settle(page, "mission"); assert.equal(await ws(), "home");
    await page.goForward(); await settle(page, "radar"); assert.equal(await ws(), "discover");
    await page.goForward(); await settle(page, "decisions"); assert.equal(await ws(), "activity");
    assert.equal(loads, 1, "back/forward reloaded the page");
    assert.equal(stream.isClosed(), false);
  });
} finally {
  await browser?.close();
  await stopServer();
  qa.done();
}
