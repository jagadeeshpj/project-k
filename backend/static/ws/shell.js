// Application shell behaviour: top-bar session mirror, Ask NEXUS, unknown-route recovery. Stop logic stays in terminal.js.
import { NexusStore } from "/assets/nexus-store.js";
import { toast } from "/assets/ws/ui.js";

const $ = (id) => document.getElementById(id);

// terminal.js writes the session label into #market-session; mirror it into the top bar without touching that code.
const source = $("market-session"), target = $("top-session");
if (source && target) {
  const sync = () => { target.textContent = source.textContent.trim() || "SESSION UNAVAILABLE"; };
  new MutationObserver(sync).observe(source, { childList: true, characterData: true, subtree: true });
  sync();
}

$("ask-nexus")?.addEventListener("click", () => window.dispatchEvent(new CustomEvent("nexus:buddy-open")));

{
  const root = $("exchange-switch");
  const syncSwitch = (ex = NexusStore.getExchange()) => {
    root?.querySelectorAll("button[data-exchange]").forEach((btn) => {
      btn.setAttribute("aria-pressed", String(btn.dataset.exchange === ex));
    });
  };
  const pushExchange = (ex) => fetch(`/api/research/exchange?exchange=${encodeURIComponent(ex)}`, { method: "PUT", keepalive: true }).catch(() => {});
  syncSwitch();
  if (NexusStore.getExchange() !== "BOTH") pushExchange(NexusStore.getExchange());
  NexusStore.subscribe("exchange", (ex) => {
    syncSwitch(ex);
    pushExchange(ex);
    window.dispatchEvent(new CustomEvent("nexus:exchange-change", { detail: ex }));
    window.dispatchEvent(new HashChangeEvent("hashchange"));
  });
  root?.addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-exchange]");
    if (btn) NexusStore.setExchange(btn.dataset.exchange);
  });
}

// Unknown hash: resolveRoute() already routed to Mission Control; say so and clean the URL.
window.addEventListener("nexus:route-unknown", (event) => {
  toast(`Unknown view "${event.detail}". Opened Mission Control.`);
  if (location.hash.replace(/^#/, "").split("?")[0] === event.detail) history.replaceState(null, "", "#mission");
});
// terminal.js navigates before this module loads, so re-resolve once to catch an unknown initial hash.
if (location.hash.length > 1) {
  const { unknown } = NexusStore.resolveRoute(location.hash);
  if (unknown) window.dispatchEvent(new CustomEvent("nexus:route-unknown", { detail: unknown }));
}

// Client timings (MR-58/60): route start -> content ready (+ LCP), names and milliseconds only, batched, fire-and-forget.
{
  const post = window.fetch.bind(window);  // original fetch: must not feed the backend-down banner below
  const queue = [];
  let started = 0, lcp = 0;  // started = ms since navigation start (0 = initial load); null once measured
  const flush = () => {
    if (lcp) { queue.push({ name: "lcp", ms: Math.round(lcp) }); lcp = 0; }
    if (!queue.length) return;
    const events = queue.splice(0, 50);
    post("/api/perf/client", { method: "POST", keepalive: true, headers: { "Content-Type": "application/json" }, body: JSON.stringify({ events }) }).catch(() => {});
  };
  window.addEventListener("hashchange", () => { started = performance.now(); });
  window.addEventListener("nexus:view", () => {
    if (started === null) return;
    const t0 = started;
    started = null;
    requestAnimationFrame(() => requestAnimationFrame(() => {
      const route = location.hash.split(/[/?]/)[0].replace(/[^A-Za-z0-9#_.:-]/g, "").slice(0, 40) || "#mission";
      queue.push({ name: `route${route}`, ms: Math.round(performance.now() - t0) });
    }));
  });
  try {
    new PerformanceObserver((list) => { lcp = list.getEntries().at(-1).startTime; }).observe({ type: "largest-contentful-paint", buffered: true });
  } catch { /* LCP not supported */ }
  setInterval(flush, 5000);
  document.addEventListener("visibilitychange", () => { if (document.visibilityState === "hidden") flush(); });
  window.__nexusPerfFlush = flush;  // e2e hook
}

// Backend-down banner: two consecutive failed /api calls (network error, or 5xx confirmed by a failing /api/health) raise it; any success clears it.
{
  let fails = 0, banner = null;
  const realFetch = window.fetch.bind(window);
  const note = (ok) => {
    fails = ok ? 0 : fails + 1;
    if (fails >= 2 && !banner) {
      banner = document.createElement("div");
      banner.setAttribute("role", "alert");
      banner.dataset.testid = "backend-banner";
      banner.style.cssText = "position:sticky;top:0;z-index:1000;padding:6px 12px;background:var(--stop);color:var(--on-stop);font:600 12px var(--font-ui)";
      banner.textContent = "NEXUS backend is not running \u2014 monitoring is inactive";
      document.body.prepend(banner);
    } else if (ok && banner) { banner.remove(); banner = null; }
  };
  const EXCHANGE_ENDPOINTS = ["/api/shortlist", "/api/discovery", "/api/opportunities", "/api/research/instruments", "/api/research/sessions", "/api/scanner", "/api/decision-centre/list"];
  const withExchange = (input) => {
    const ex = NexusStore.getExchange();
    if (ex === "BOTH" || typeof input !== "string") return input;
    const base = input.startsWith("/api/") ? input : input.startsWith(location.origin + "/api/") ? input.slice(location.origin.length) : null;
    if (!base || !EXCHANGE_ENDPOINTS.some((p) => base === p || base.startsWith(p + "?") || base.startsWith(p + "/"))) return input;
    const u = new URL(input, location.origin);
    if (!u.searchParams.has("exchange")) u.searchParams.set("exchange", ex);
    return input.startsWith("http") ? u.toString() : u.pathname + u.search;
  };
  window.fetch = (input, init) => {
    const target = withExchange(input);
    const url = typeof target === "string" ? target : target?.url ?? "";
    const api = url.startsWith("/api/") || url.includes(`${location.origin}/api/`);
    const p = realFetch(target, init);
    // A 5xx can be a healthy backend reporting Upstox disconnected (503); only count it when /api/health also fails.
    if (api) p.then((r) => {
      if (r.status < 500) return note(true);
      realFetch("/api/health").then((h) => note(h.ok), () => note(false));
    }, () => note(false));
    return p;
  };
}
