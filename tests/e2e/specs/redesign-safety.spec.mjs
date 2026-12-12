// L10 QA: safety. PAPER MODE + Emergency Stop visible on every workspace/viewport, ungated manual BUY refused, foreign Host header refused.
import assert from "node:assert/strict";
import http from "node:http";
import { startServer, stopServer } from "../lib/server.mjs";
import { PORT, WORKSPACES, checker, launch, newPage, gotoWorkspace, setHash } from "../lib/redesign.mjs";

const SIZES = ["1366x768", "1920x1080", "1366x768-125pct", "390x844"];
const qa = checker("redesign-safety");
let browser;
const rawGet = (host, path) => new Promise((res, rej) => http.get({ host: "127.0.0.1", port: PORT, path, headers: { Host: host } }, (r) => { let d = ""; r.on("data", (c) => (d += c)); r.on("end", () => res({ status: r.statusCode, body: d })); }).on("error", rej));
try {
  const url = await startServer({ port: PORT });
  browser = await launch();

  for (const size of SIZES) {
    const { context, page } = await newPage(browser, size);
    await gotoWorkspace(page, url, "mission");
    for (const cfg of WORKSPACES) {
      await qa.check(`PAPER MODE + Emergency Stop visible on #${cfg.hash} at ${size}`, async () => {
        await setHash(page, cfg.hash);
        const r = await page.evaluate(() => {
          const inView = (e) => { if (!e) return false; const b = e.getBoundingClientRect(), s = getComputedStyle(e); return s.visibility !== "hidden" && s.display !== "none" && b.width > 0 && b.height > 0 && b.right > 0 && b.bottom > 0 && b.left < innerWidth && b.top < innerHeight; };
          const paper = [...document.querySelectorAll("body *")].find((e) => e.children.length < 3 && /^\s*PAPER MODE\s*$/i.test(e.textContent) && inView(e));
          const stop = [...document.querySelectorAll("button")].find((b) => /emergency\s*stop/i.test(b.textContent + (b.getAttribute("aria-label") || "")) && inView(b));
          return { paper: !!paper, stop: !!stop };
        });
        assert.ok(r.paper, "PAPER MODE not visible in viewport");
        assert.ok(r.stop, "Emergency Stop not visible in viewport");
      });
    }
    await context.close();
  }

  const post = (path, body) => fetch(url + path, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body) });
  await qa.check("manual BUY with no investor verdict is refused with the gate reason", async () => {
    const before = await (await fetch(url + "/api/dashboard")).json();
    const r = await post("/api/orders", { symbol: "RELIANCE", side: "BUY", quantity: 1 });
    const body = await r.json();
    assert.ok(r.status >= 400 && r.status < 500, `expected 4xx, got ${r.status}`);
    assert.match(String(body.detail), /investor gate/i, "reason is not the investor-gate reason: " + JSON.stringify(body));
    assert.match(String(body.detail), /no investor analysis|verdict/i);
    const after = await (await fetch(url + "/api/dashboard")).json();
    assert.equal(after.cash, before.cash, "cash changed: order was not refused");
  });
  await qa.check("live execution stays hard-disabled", async () => {
    const h = await (await fetch(url + "/api/health")).json();
    assert.equal(h.mode, "PAPER"); assert.equal(h.live_execution_enabled, false);
  });
  await qa.check("Host header attacker.example gets 403 (raw Node request)", async () => {
    const bad = await rawGet("attacker.example", "/api/health");
    assert.equal(bad.status, 403, bad.body);
    const bad2 = await rawGet("attacker.example", "/");
    assert.equal(bad2.status, 403, "page served to a foreign Host");
    assert.equal((await rawGet(`127.0.0.1:${PORT}`, "/api/health")).status, 200, "loopback Host should still work");
  });
} finally {
  await browser?.close();
  await stopServer();
  qa.done();
}
