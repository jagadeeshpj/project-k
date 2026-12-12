// L10 QA: per workspace x 7 baseline viewports: console/network clean, no overflow, axe, keyboard reach + focus ring, screenshot.
import assert from "node:assert/strict";
import { startServer, stopServer } from "../lib/server.mjs";
import { ALL_VIEWPORTS, collectConsole, assertNoOverflow, shot } from "../lib/checks.mjs";
import { runAxe, assertNoAxeViolations } from "../lib/a11y.mjs";
import { PORT, WORKSPACES, checker, launch, newPage, gotoWorkspace, setHash, assertContent } from "../lib/redesign.mjs";

const qa = checker("redesign-quality");
let browser;

// Tab from the top of the page; record where focus lands. Needs the nav and the main content reached, every stop with a visible focus indicator.
async function tabTour(page, max = 70) {
  // blur() alone keeps the sequential-focus start point inside the previous workspace; focusing <body> resets it to the top.
  await page.evaluate(() => { document.activeElement?.blur(); const b = document.body; b.tabIndex = -1; b.focus(); b.removeAttribute("tabindex"); window.scrollTo(0, 0); });
  const stops = [];
  for (let i = 0; i < max; i++) {
    await page.keyboard.press("Tab");
    const s = await page.evaluate(() => {
      const e = document.activeElement;
      if (!e || e === document.body) return null;
      const cs = getComputedStyle(e);
      const ring = (cs.outlineStyle !== "none" && parseFloat(cs.outlineWidth) > 0) || (cs.boxShadow && cs.boxShadow !== "none");
      return { tag: e.tagName.toLowerCase() + (e.id ? "#" + e.id : ""), nav: !!e.closest("nav, #rail, #rail-toggle, .ws-tabs") || e.id === "rail-toggle", main: !!e.closest("#workspace-content"), ring: !!((e.matches(":focus-visible") || (e.matches("input[type=date]") && e.matches(":focus-within"))) && ring) };
    });
    if (s) stops.push(s);
    if (stops.some((x) => x.main) && stops.some((x) => x.nav) && i > 5 && stops.at(-1)?.main) break;
  }
  return stops;
}

try {
  const url = await startServer({ port: PORT });
  browser = await launch();
  for (const vp of Object.keys(ALL_VIEWPORTS)) {
    const { context, page } = await newPage(browser, vp);
    const log = collectConsole(page);
    await gotoWorkspace(page, url, "mission");
    for (const cfg of WORKSPACES) {
      const tag = `#${cfg.hash} @ ${vp}`;
      const mark = { e: log.errors.length, f: log.failedRequests.length };
      let navErr;
      try { await setHash(page, cfg.hash); await page.waitForTimeout(600); } catch (e) { navErr = e; }
      await qa.check(`${tag}: route applied`, async () => { if (navErr) throw navErr; });
      await qa.check(`${tag}: 0 console errors, 0 failed requests`, async () => {
        const errors = log.errors.slice(mark.e), failed = log.failedRequests.slice(mark.f);
        assert.deepEqual({ errors, failed }, { errors: [], failed: [] });
      });
      await qa.check(`${tag}: no horizontal overflow`, () => assertNoOverflow(page));
      await qa.check(`${tag}: axe no critical/serious`, async () => assertNoAxeViolations(await runAxe(page)));
      let stops = [];
      await qa.check(`${tag}: keyboard reaches nav`, async () => { stops = await tabTour(page); assert.ok(stops.some((s) => s.nav), "Tab never reached the navigation"); });
      await qa.check(`${tag}: keyboard reaches main content`, async () => assert.ok(stops.some((s) => s.main), "Tab never reached #workspace-content"), { kind: "content" });
      await qa.check(`${tag}: focus is visible on every Tab stop`, async () => { const bad = stops.filter((s) => !s.ring).map((s) => s.tag); assert.ok(stops.length && !bad.length, `no visible focus ring on: ${[...new Set(bad)].join(", ") || "(no focus stops)"}`); });
      await qa.check(`${tag}: real content`, () => assertContent(page, cfg), { kind: "content" });
      await shot(page, "accel", "qa", cfg.name, vp).catch(() => {});
    }
    await context.close();
  }
} finally {
  await browser?.close();
  await stopServer();
  qa.done();
}
