// Shared data + helpers for the redesign-*.spec.mjs cross-cutting QA specs (lane L10).
import { chromium } from "playwright";
import { ALL_VIEWPORTS } from "./checks.mjs";

export const PORT = Number(process.env.E2E_REDESIGN_PORT) || 8780;
export const SHOT_DIR = ["accel", "qa"]; // docs/redesign/screenshots/accel/qa/

// ids: values window dataset nexusWorkspace may take for the route (legacy shells keep their old id until a lane swaps them).
// containers: section ids that may host it (#ws-*). If none exists in the DOM the workspace is still the legacy view.
export const WORKSPACES = [
  { name: "home", hash: "home", ids: ["home", "mission"], containers: ["ws-home", "ws-mission"], subs: [] },
  { name: "mission", hash: "mission", ids: ["home", "mission"], containers: ["ws-home", "ws-mission"], subs: ["monitor"] },
  { name: "discover", hash: "discover", ids: ["discover", "radar"], containers: ["ws-discover", "ws-radar"], subs: ["ranked", "momentum", "volume", "watchlist", "tracking", "sectors", "ipos", "events", "news", "breakouts"] },
  { name: "radar", hash: "radar", ids: ["discover", "radar"], containers: ["ws-discover", "ws-radar"], subs: ["ranked", "funnel", "tracking", "momentum", "volume", "breakouts", "sectors", "events", "governance", "ipos", "long-term", "watchlists"] },
  { name: "ai-research", hash: "ai-research", ids: ["ai-research", "research-terminal"], containers: ["ws-ai-research", "ws-research-terminal"], subs: ["technical", "fundamental", "news-events", "order-flow", "ai-reviews"] },
  { name: "portfolio", hash: "portfolio", ids: ["portfolio", "guardian"], containers: ["ws-portfolio", "ws-guardian"], subs: ["overview", "positions", "trading", "performance"] },
  { name: "activity", hash: "activity", ids: ["activity", "decisions"], containers: ["ws-activity", "ws-decisions"], subs: ["decisions", "alerts", "news-risks", "trades", "sessions", "audit", "holds-blocks"] },
  { name: "decisions", hash: "decisions", ids: ["activity", "decisions"], containers: ["ws-activity", "ws-decisions"], subs: ["all", "timeline", "holds"] },
  { name: "guardian", hash: "guardian", ids: ["portfolio", "guardian"], containers: ["ws-portfolio", "ws-guardian"], subs: ["paper", "real", "rotation", "risk"] },
  { name: "research-terminal", hash: "research-terminal", ids: ["ai-research", "research-terminal"], containers: ["ws-ai-research", "ws-research-terminal"], subs: ["overview", "financials", "technicals", "ownership", "corporate", "peers", "scenarios", "runs"] },
  { name: "terminal", hash: "terminal", ids: ["terminal", "trading"], containers: ["ws-terminal", "ws-trading"], subs: [] },
  { name: "lab", hash: "lab", ids: ["portfolio", "lab"], containers: ["ws-portfolio", "ws-lab"], subs: ["performance", "outcomes", "backtest", "validation", "stress", "sessions", "reports"] },
  { name: "settings", hash: "settings", ids: ["settings"], containers: ["ws-settings"], subs: ["general", "appearance", "market-data", "trading-risk", "research", "ai-providers", "notifications", "storage", "security", "diagnostics", "system-recovery"] },
];

// INFORMATION_ARCHITECTURE.md section 5 rows 1-30 (old hashes) + row 31 (empty hash).
export const LEGACY_HASHES = ["overview", "command", "terminal", "chart", "scanner", "session", "ai-center", "live", "monitor", "agents", "ai-router", "usage",
  "research-studio", "market-research", "buddy", "investment", "intelligence", "portfolio", "performance", "holdings", "research", "settings", "upstox",
  "providers", "engine", "intelligence-settings", "risk", "notifications", "system", "recovery", ""];

// Named checks: prints PASS/FAIL per assertion, exits 1 when any fail. kind "content" = depends on the workspace being built
// (set QA_CONTENT=skip to leave those out); everything else is structural.
export function checker(spec) {
  const results = [];
  const skipContent = process.env.QA_CONTENT === "skip";
  return {
    results,
    async check(name, fn, { kind = "structural" } = {}) {
      if (kind === "content" && skipContent) return;
      try { await fn(); results.push({ name, kind, ok: true }); console.log(`PASS [${kind}] ${name}`); }
      catch (e) { results.push({ name, kind, ok: false, why: String(e.message || e).split("\n").slice(0, 4).join(" | ").slice(0, 300) }); console.log(`FAIL [${kind}] ${name}: ${String(e.message || e).split("\n").slice(0, 4).join(" | ").slice(0, 300)}`); }
    },
    done() {
      const bad = results.filter((r) => !r.ok), by = (k) => bad.filter((r) => r.kind === k).length;
      console.log(`${spec}: ${results.length - bad.length}/${results.length} passed; failed structural=${by("structural")} content=${by("content")}`);
      process.exitCode = bad.length ? 1 : 0;
    },
  };
}

export async function launch() {
  // Bundled Chromium first (the QA brief); fall back to installed Edge (same engine, what the A1-5 harness uses).
  // --no-proxy-server: each new context otherwise resolves the system proxy (WPAD/PAC) before even 127.0.0.1, ~1.3-2 s per
  // navigation before the HTML request starts, which dominated measured FCP/LCP. Loopback only, so no proxy is ever needed.
  const args = ["--no-proxy-server"];
  try { return await chromium.launch({ args }); } catch { return chromium.launch({ channel: "msedge", args }); }
}

export async function newPage(browser, vpKey, { init } = {}) {
  const { deviceScaleFactor, ...viewport } = ALL_VIEWPORTS[vpKey];
  const context = await browser.newContext({ viewport, deviceScaleFactor: deviceScaleFactor || 1 });
  if (init) await context.addInitScript(init);
  return { context, page: await context.newPage() };
}

export async function gotoWorkspace(page, url, hash) {
  await page.goto(`${url}/#${hash}`);
  await settle(page, hash);
}

// Wait until the route is applied by terminal.js navigate() and the first render pass had a moment.
export async function settle(page, hash) {
  const ws = hash.split("/")[0];
  const cfg = WORKSPACES.find((w) => w.hash === ws);
  if (cfg) await page.waitForFunction((ids) => ids.includes(document.documentElement.dataset.nexusWorkspace), cfg.ids, { timeout: 10000 });
  else await page.waitForFunction(() => !!document.documentElement.dataset.nexusView, null, { timeout: 10000 });
  await page.waitForLoadState("networkidle").catch(() => {});
  await page.waitForTimeout(400);
}

export async function setHash(page, hash) {
  await page.evaluate((h) => { location.hash = h; }, hash);
  await settle(page, hash);
}

// Which "container" is the workspace: the #ws-* section if one exists in the DOM, else null (legacy view).
export function containerOf(page, cfg) {
  return page.evaluate((ids) => ids.find((id) => document.getElementById(id)) || null, cfg.containers);
}

// Content check for a workspace route (data-driven, same for placeholder and real content).
export async function assertContent(page, cfg) {
  const info = await page.evaluate((containers) => {
    const id = containers.find((c) => document.getElementById(c));
    const root = id ? document.getElementById(id) : document.getElementById("workspace-content");
    const vis = (e) => e.getClientRects().length > 0 && getComputedStyle(e).visibility !== "hidden";
    const parts = [...root.querySelectorAll(id ? ".ws-panel, .ws-table" : ".ws-panel, .ws-table, .panel")].filter(vis);
    return { id, parts: parts.length, built: /being built/i.test(root.innerText), hidden: root.hidden };
  }, cfg.containers);
  if (info.built) throw new Error("placeholder text 'being built' is still shown");
  if (!info.parts) throw new Error(`no visible .ws-panel/.ws-table in ${info.id ? "#" + info.id : "legacy workspace"}`);
}
