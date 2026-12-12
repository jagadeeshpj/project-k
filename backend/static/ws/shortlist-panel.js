// Mission Control shortlist panel (DS §13). Unmounted until Task 18. DOM is built once and updated in place.
import { h, panel, badge, stateMsg, fmtNum, fmtPct, fmtTime, poll } from "/assets/ws/ui.js";

const HORIZONS = ["intraday", "swing", "short_term", "long_term", "multibagger"];
const FRESH_KIND = { FRESH: "pos", AGING: "warn", STALE: "neg", UNAVAILABLE: "", BLOCKED: "neg" };
const label = (s) => String(s ?? "—").replaceAll("_", " ");
const defaultFetch = async (path, opts) => {
  const r = await fetch(path, opts);
  if (!r.ok) throw new Error(`${path} ${r.status}`);
  return r.json();
};
const list = (items, render, empty) => (items?.length ? h("ul", { class: "sl-list" }, items.map(render)) : stateMsg("empty", empty));
const kv = (obj) => Object.entries(obj || {}).filter(([, v]) => v == null || typeof v !== "object").map(([k, v]) => `${label(k)}: ${v ?? "—"}`);

export function mountShortlistPanel(root, { fetchJson = defaultFetch, pollMs = 6000 } = {}) {
  if (!document.querySelector("link[data-shortlist-css]")) document.head.append(h("link", { rel: "stylesheet", href: "/assets/ws/shortlist-panel.css", "data-shortlist-css": "" }));
  let horizon = HORIZONS[0], stopPoll, dead = false, rows = null;
  const slots = {};
  const slot = (id, title, extra = {}) => { slots[id] = h("div", { ...extra }); return panel(title, slots[id]); };
  const tabBtns = HORIZONS.map((hz) => h("button", { type: "button", "data-testid": `horizon-tab-${hz}`, "aria-pressed": hz === horizon ? "true" : "false", onclick: () => { horizon = hz; tabBtns.forEach((b, i) => b.setAttribute("aria-pressed", HORIZONS[i] === hz ? "true" : "false")); refresh(); } }, label(hz)));
  const down = h("div", { class: "sl-down", "data-testid": "backend-down", role: "alert", hidden: true }, "Backend unreachable: monitoring is inactive. Showing the last known data.");

  const el = h("div", { class: "sl-panel", "data-testid": "shortlist-panel" },
    down,
    h("div", { class: "sl-top" },
      h("div", {}, h("span", { class: "sl-k" }, "Monitoring "), h("span", { "data-testid": "monitoring-state" }, "—")),
      h("div", {}, h("span", { class: "sl-k" }, "Stage "), h("span", { "data-testid": "stage" }, "—")),
      h("div", {}, h("span", { class: "sl-k" }, "Shortlist scan "), h("span", { "data-testid": "scan-progress" }, "—")),
      h("div", {}, h("span", { class: "sl-k" }, "Next reassessment "), h("span", { "data-testid": "next-reassessment" }, "—")),
      h("div", {}, h("span", { class: "sl-k" }, "Last refresh "), h("span", { "data-testid": "last-refresh" }, "—"))),
    h("nav", { class: "sl-tabs", "aria-label": "Horizon" }, tabBtns),
    h("div", { class: "sl-grid" },
      slot("shortlist", "Current shortlist"),
      slot("tracked", "Tracked stocks and why"),
      slot("ai", "AI task and specialists"),
      slot("decisions", "Decisions and evidence"),
      slot("data", "Data freshness"),
      slot("speed", "Speed and ETA"),
      slot("usage", "API, AI and resource usage", { "data-testid": "usage" }),
      slot("delays", "Delays"),
      slot("blocked", "Blocked candidates")));
  root.replaceChildren(el);
  const q = (id) => el.querySelector(`[data-testid="${id}"]`);
  const put = (id, v) => { q(id).textContent = v; };

  function renderRows() {
    slots.shortlist.replaceChildren(!rows ? stateMsg("loading", "Loading…") : !rows.length ? stateMsg("empty", "No shortlist for this horizon yet.") :
      h("table", { class: "ws-table" },
        h("thead", {}, h("tr", {}, ["#", "Symbol", "Score", "Status", "Freshness"].map((t) => h("th", { scope: "col" }, t)))),
        h("tbody", {}, rows.map((r) => h("tr", { "data-testid": "shortlist-row", "data-freshness": r.freshness ?? "UNAVAILABLE" },
          h("td", {}, r.rank ?? "—"),
          h("td", {}, h("strong", {}, r.symbol ?? "—"), r.name ? h("span", { class: "sl-name" }, ` ${r.name}`) : null),
          h("td", {}, r.score == null ? "UNAVAILABLE" : fmtNum(r.score, 1)),
          h("td", {}, label(r.status)),
          h("td", {}, badge(r.freshness ?? "UNAVAILABLE", FRESH_KIND[r.freshness] ?? "")))))));
  }

  function render(t) {
    const p = t.pipeline || {}, s1 = t.stage1 || {}, nx = t.next || {}, lo = t.last_ok || {}, sp = t.speed || {};
    put("monitoring-state", label(t.monitoring?.state ?? "UNAVAILABLE") + (t.monitoring?.gaps?.length ? ` (${t.monitoring.gaps.length} gap${t.monitoring.gaps.length > 1 ? "s" : ""})` : ""));
    put("stage", `${label(p.stage ?? "UNAVAILABLE")}${p.window ? ` · ${label(p.window)}` : ""}${p.modes?.length ? ` · ${p.modes.join(", ")}` : ""}`);
    put("scan-progress", s1.universe == null ? "UNAVAILABLE" : `${s1.scanned ?? 0} scanned, ${s1.remaining ?? 0} remaining of ${s1.universe}`);
    put("next-reassessment", nx.reassessment_at ? fmtTime(nx.reassessment_at) : "—");
    put("last-refresh", Object.entries(lo).map(([k, v]) => `${k} ${v ? fmtTime(v) : "—"}`).join(" · ") || "—");

    slots.tracked.replaceChildren(h("p", { class: "sl-k" }, `${t.tracked?.count ?? 0} tracked`),
      list(t.tracked?.items, (i) => h("li", { "data-testid": "tracked-item" }, h("strong", {}, i.symbol), ` ${(i.reasons || []).map(label).join(", ") || "no reason recorded"}`), "Nothing tracked."));

    const cur = t.ai?.current;
    slots.ai.replaceChildren(cur ? h("div", {}, h("p", {}, `${cur.symbol ?? "—"} · ${label(cur.horizon)} · ${cur.research_id ?? ""}`),
      h("ul", { class: "sl-list" }, (cur.roles || []).map((r) => h("li", { "data-testid": `ai-role-${r.role}` }, `${label(r.role)}: `, badge(label(r.state), r.state === "done" ? "pos" : r.state === "failed" ? "neg" : "info"))))) : stateMsg("empty", "No AI task running."));

    slots.decisions.replaceChildren(list(t.decisions, (d) => h("li", { "data-testid": "decision-item" }, h("strong", {}, d.symbol), ` ${label(d.horizon)} `, badge(label(d.outcome), d.outcome === "BLOCKED" ? "neg" : d.outcome === "ENGINE_ELIGIBLE" ? "pos" : ""), ` ${(d.reasons || []).join("; ")}`), "No decisions yet."));

    slots.data.replaceChildren(h("ul", { class: "sl-list" }, Object.entries(t.data || {}).map(([k, v]) => h("li", {}, `${label(k)}: ${v?.fresh ?? "—"} fresh, ${v?.stale ?? "—"} stale, ${v?.unavailable ?? "—"} unavailable`))));
    slots.speed.textContent = `${sp.instruments_per_s == null ? "—" : fmtNum(sp.instruments_per_s, 1)} instruments/s · ${sp.reviews_per_h == null ? "—" : fmtNum(sp.reviews_per_h, 1)} reviews/h · ETA ${sp.eta_s == null ? "unavailable" : `${Math.round(sp.eta_s)} s`}`;

    const u = t.usage || {};
    slots.usage.replaceChildren(...["upstox", "ai", "resources"].map((k) => h("p", {}, h("span", { class: "sl-k" }, `${label(k)} `), kv(u[k]).join(" · ") || "unavailable")));

    slots.delays.replaceChildren(list(t.delays, (d) => h("li", { "data-testid": "delay-item" }, h("strong", {}, d.code), ` ${d.message ?? ""}`, d.since ? ` since ${fmtTime(d.since)}` : ""), "No delays."));
    slots.blocked.replaceChildren(list(t.blocked, (b) => h("li", { "data-testid": "blocked-item" }, h("strong", {}, b.symbol), ` ${label(b.horizon)}: ${(b.reasons || []).join("; ")}`), "Nothing blocked."));
  }

  async function refresh() {
    if (dead) return;
    const hz = horizon;
    try {
      const [t, l] = await Promise.all([fetchJson("/api/shortlist/telemetry"), fetchJson(`/api/shortlist?horizon=${hz}`)]);
      if (dead) return;
      // ponytail: full list each poll; use ?since=revision when lists get large
      if (hz === horizon) { rows = Array.isArray(l) ? l : l?.rows || []; renderRows(); }
      render(t);
      down.hidden = true;
    } catch {
      if (!dead) down.hidden = false; // keep the last rows
    }
  }

  renderRows();
  Promise.resolve(fetchJson("/api/shortlist/wake", { method: "POST" })).catch(() => {});
  refresh();
  stopPoll = poll("shortlist-panel", refresh, pollMs, "mission"); // registerPoller skips hidden tabs
  return { refresh, destroy() { dead = true; stopPoll?.(); root.replaceChildren(); } };
}
