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
  window.fetch = (input, init) => {
    const url = typeof input === "string" ? input : input?.url ?? "";
    const api = url.startsWith("/api/") || url.includes(`${location.origin}/api/`);
    const p = realFetch(input, init);
    // A 5xx can be a healthy backend reporting Upstox disconnected (503); only count it when /api/health also fails.
    if (api) p.then((r) => {
      if (r.status < 500) return note(true);
      realFetch("/api/health").then((h) => note(h.ok), () => note(false));
    }, () => note(false));
    return p;
  };
}
