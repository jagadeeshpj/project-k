// Application shell behaviour: top-bar session mirror, Ask NEXUS, unknown-route recovery. Stop logic stays in terminal.js.
import { NexusStore } from "/assets/nexus-store.js";
import { toast } from "/assets/ws/ui.js";

const $ = (id) => document.getElementById(id);

// terminal.js writes the session label into #market-session; mirror it into the top bar without touching that code.
const source = $("market-session"), target = $("top-session");
if (source && target) {
  const toneOf = (txt) => {
    const u = txt.toUpperCase();
    if (u.includes("SIMULAT")) return "sim";
    if (u.includes("CLOSING") || u.includes("PRE_OPEN") || u.includes("PRE-OPEN")) return "closing";
    if (u.includes("OPEN") && !u.includes("CLOSED")) return "open";
    return "closed";
  };
  const sync = () => {
    const txt = source.textContent.trim() || "SESSION UNAVAILABLE";
    target.textContent = txt;
    target.dataset.sessionTone = toneOf(txt);
  };
  new MutationObserver(sync).observe(source, { childList: true, characterData: true, subtree: true });
  sync();
}

// Trader keyboard shortcuts: ? (cheat sheet), / (focus search), Alt+B (Ask NEXUS), G then H/D/R/P/A/S (workspace jump).
{
  const CHORDS = { h: "#home", d: "#discover", r: "#ai-research", p: "#portfolio", a: "#activity", s: "#settings" };
  let chordPending = false, chordTimer = null, helpDlg = null;

  const openShortcutHelp = () => {
    if (!helpDlg) {
      helpDlg = document.createElement("dialog");
      helpDlg.id = "shortcut-help";
      helpDlg.setAttribute("closedby", "any");
      helpDlg.setAttribute("aria-labelledby", "shortcut-help-title");
      const rows = [
        ["Ctrl + K", "Command palette & stock search"],
        ["/", "Focus current filter / search"],
        ["?", "Toggle keyboard shortcuts"],
        ["Alt + B", "Open Ask NEXUS Buddy"],
        ["G then H", "Home"],
        ["G then D", "Discover"],
        ["G then R", "AI Research"],
        ["G then P", "Portfolio"],
        ["G then A", "Activity"],
        ["G then S", "Settings"],
      ];
      const hdr = document.createElement("header");
      const h1 = document.createElement("h1");
      h1.id = "shortcut-help-title";
      h1.textContent = "Keyboard Shortcuts";
      const form = document.createElement("form");
      form.method = "dialog";
      const closeBtn = document.createElement("button");
      closeBtn.type = "submit";
      closeBtn.className = "sk-close";
      closeBtn.setAttribute("autofocus", "");
      closeBtn.textContent = "Close";
      form.append(closeBtn);
      hdr.append(h1, form);

      const body = document.createElement("div");
      body.className = "sk-body";
      const grid = document.createElement("div");
      grid.className = "sk-grid";
      for (const [k, label] of rows) {
        const row = document.createElement("div");
        row.className = "sk-row";
        const span = document.createElement("span");
        span.textContent = label;
        const kbd = document.createElement("kbd");
        kbd.textContent = k;
        row.append(span, kbd);
        grid.append(row);
      }
      const note = document.createElement("small");
      note.style.color = "var(--muted)";
      note.textContent = "All execution shortcuts stay strictly in PAPER MODE. Real broker orders remain permanently locked.";
      body.append(grid, note);
      helpDlg.append(hdr, body);
      helpDlg.addEventListener("close", () => { helpDlg.returnValue = ""; });
      if (!("closedBy" in HTMLDialogElement.prototype)) {
        let downOutside = false;
        const outside = (e) => {
          const r = helpDlg.getBoundingClientRect();
          return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
        };
        helpDlg.addEventListener("pointerdown", (e) => { downOutside = outside(e); });
        helpDlg.addEventListener("pointerup", (e) => { if (downOutside && outside(e)) helpDlg.close(); });
      }
      document.body.append(helpDlg);
    }
    if (helpDlg.open) helpDlg.close();
    else helpDlg.showModal();
  };

  window.addEventListener("keydown", (e) => {
    const tag = e.target?.tagName;
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || e.target?.isContentEditable) return;
    if (e.ctrlKey || e.metaKey) return;
    if (e.altKey && e.key.toLowerCase() === "b") {
      e.preventDefault();
      window.dispatchEvent(new CustomEvent("nexus:buddy-open", { detail: { symbol: NexusStore.get("symbol") || "" } }));
      return;
    }
    if (e.altKey) return;
    if (document.querySelector("dialog[open]") && !(e.key === "?" && helpDlg?.open)) return;

    if (e.key === "?") {
      e.preventDefault();
      openShortcutHelp();
      return;
    }
    if (e.key === "/") {
      const ws = document.documentElement.dataset.nexusWorkspace;
      const search = ws ? document.querySelector(`#ws-${ws} input[type="search"]`) : null;
      if (search && search.offsetParent !== null) {
        e.preventDefault();
        search.focus();
      } else {
        e.preventDefault();
        $("search-open")?.click();
      }
      return;
    }
    const lower = e.key.toLowerCase();
    if (chordPending) {
      clearTimeout(chordTimer);
      chordPending = false;
      if (CHORDS[lower]) {
        e.preventDefault();
        location.hash = CHORDS[lower];
      }
      return;
    }
    if (lower === "g") {
      chordPending = true;
      chordTimer = setTimeout(() => { chordPending = false; }, 900);
    }
  });
}

$("ask-nexus")?.addEventListener("click", () => window.dispatchEvent(new CustomEvent("nexus:buddy-open", { detail: { symbol: NexusStore.get("symbol") || "" } })));

// Dark / light theme toggle persisted in localStorage; follows system preference changes when no manual override is saved.
{
  const KEY = "nexus.theme";
  const btn = $("theme-toggle");
  const root = document.documentElement;
  const mq = window.matchMedia?.("(prefers-color-scheme: dark)");
  const apply = (theme) => {
    const next = theme === "light" ? "light" : "dark";
    root.dataset.theme = next;
    if (btn) {
      btn.setAttribute("aria-pressed", String(next === "light"));
      btn.title = next === "light" ? "Switch to dark theme" : "Switch to light theme";
    }
  };
  let saved = null;
  try { saved = localStorage.getItem(KEY); } catch { saved = null; }
  apply(saved || root.dataset.theme || "dark");
  btn?.addEventListener("click", () => {
    const next = root.dataset.theme === "light" ? "dark" : "light";
    apply(next);
    try { localStorage.setItem(KEY, next); } catch { /* ignore storage errors */ }
  });
  mq?.addEventListener?.("change", (e) => {
    try { if (!localStorage.getItem(KEY)) apply(e.matches ? "dark" : "light"); } catch { /* ignore */ }
  });
}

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

// Unknown hash: resolveRoute() already routed to Home; say so and clean the URL.
window.addEventListener("nexus:route-unknown", (event) => {
  toast(`Unknown view "${event.detail}". Opened Home.`);
  if (location.hash.replace(/^#/, "").split("?")[0] === event.detail) history.replaceState(null, "", "#home");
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
      const route = location.hash.split(/[/?]/)[0].replace(/[^A-Za-z0-9#_.:-]/g, "").slice(0, 40) || "#home";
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

// Read-only Upstox auth expiry banner. Skipped in fixture mode so Playwright fixture specs stay unaffected.
{
  const realFetch = window.fetch.bind(window);
  let authBanner = null, timer = null;
  const syncBanner = (s) => {
    const expired = Boolean(s?.enabled && (s.token_status === "EXPIRED" || s.websocket === "AUTH_FAILED"));
    if (expired) {
      if (!authBanner) {
        authBanner = document.createElement("div");
        authBanner.setAttribute("role", "status");
        authBanner.dataset.testid = "upstox-auth-banner";
        authBanner.style.cssText = "display:flex;align-items:center;justify-content:space-between;gap:12px;padding:6px 14px;background:linear-gradient(90deg,rgb(245 158 11 / .22),rgb(245 158 11 / .08));color:var(--warn);font:600 12px var(--font-ui);border-bottom:1px solid rgb(245 158 11 / .45)";
        const msg = document.createElement("span");
        msg.textContent = "Upstox read-only authentication expired (EXPIRED / AUTH FAILED). Live quotes paused — using historical/cached data where available.";
        const link = document.createElement("a");
        link.href = "#settings/market-data";
        link.textContent = "Reconnect Upstox";
        link.style.cssText = "color:var(--warn);background:var(--warn-tint);border:1px solid rgb(245 158 11 / .55);border-radius:999px;padding:2px 10px;text-decoration:none;white-space:nowrap;font-weight:700";
        authBanner.append(msg, link);
        document.body.prepend(authBanner);
      }
    } else if (authBanner) {
      authBanner.remove();
      authBanner = null;
    }
  };
  const checkAuth = () => {
    if (document.documentElement.dataset.marketMode === "fixture") return;
    realFetch("/api/upstox/status", { cache: "no-store" })
      .then((r) => (r.ok ? r.json() : null))
      .then((s) => { if (s) syncBanner(s); })
      .catch(() => {});
  };
  checkAuth();
  setInterval(checkAuth, 60000);
  window.addEventListener("hashchange", () => {
    clearTimeout(timer);
    timer = setTimeout(checkAuth, 500);
  });
}
