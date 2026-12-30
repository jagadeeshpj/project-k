// Mission Control shortlist panel (DS §13). Unmounted until Task 18. DOM is built once and updated in place.
import { h, panel, badge, stateMsg, fmtNum, fmtPct, fmtTime, poll, selectSymbol } from "/assets/ws/ui.js";

const HORIZONS = ["intraday", "swing", "short_term", "long_term", "multibagger"];
const FRESH_KIND = { FRESH: "pos", AGING: "warn", STALE: "neg", UNAVAILABLE: "", BLOCKED: "neg" };
const label = (s) => String(s ?? "—").replaceAll("_", " ");
const defaultFetch = async (path, opts) => {
  const r = await fetch(path, opts);
  if (!r.ok) throw new Error(`${path} ${r.status}`);
  return r.json();
};
const list = (items, render, empty) => (items?.length ? h("ul", { class: "sl-list" }, items.map(render)) : stateMsg("empty", empty));
const fmtKvVal = (k, v) => {
  if (v == null) return "—";
  if (typeof v === "number" && v > 1e9 && (/(?:_at|_ts|tick|time|test)$/i.test(k))) return `${fmtTime(v)} IST`;
  return String(v);
};
const kv = (obj) => Object.entries(obj || {}).filter(([, v]) => v == null || typeof v !== "object").map(([k, v]) => `${label(k)}: ${fmtKvVal(k, v)}`);
const fmtResearch = (res) => {
  if (!res || typeof res !== "object") return "—";
  const parts = [];
  if (res.state) parts.push(label(res.state));
  const ok = res.ok_count ?? res.completed_count ?? res.specialists_ok;
  const fail = res.failed_count ?? res.specialists_failed;
  if (ok != null || fail != null) parts.push(`${ok ?? 0}✓/${fail ?? 0}✗`);
  const ts = res.completed_at ?? res.finished_at ?? res.updated_at;
  if (ts) parts.push(`${fmtTime(ts)} IST`);
  return parts.join(" · ") || "—";
};

export function mountShortlistPanel(root, { fetchJson = defaultFetch, pollMs = 6000, initialTelemetry = null } = {}) {
  if (!document.querySelector("link[data-shortlist-css]")) document.head.append(h("link", { rel: "stylesheet", href: "/assets/ws/shortlist-panel.css", "data-shortlist-css": "" }));
  let horizon = HORIZONS[0], stopPoll, dead = false, rows = null, ctrl = null, pendingInit = initialTelemetry;
  const revisions = {};
  const rowsByHorizon = {};
  const slots = {};
  const slot = (id, title, extra = {}) => { slots[id] = h("div", { ...extra }); return panel(title, slots[id]); };
  const tabBtns = HORIZONS.map((hz) => h("button", { type: "button", "data-testid": `horizon-tab-${hz}`, "aria-pressed": hz === horizon ? "true" : "false", onclick: () => {
    horizon = hz;
    tabBtns.forEach((b, i) => b.setAttribute("aria-pressed", HORIZONS[i] === hz ? "true" : "false"));
    rows = hz in rowsByHorizon ? rowsByHorizon[hz] : null;
    renderRows();
    refresh();
  } }, label(hz)));
  const down = h("div", { class: "sl-down", "data-testid": "backend-down", role: "alert", hidden: true }, "Backend unreachable: monitoring is inactive. Showing the last known data.");

  const el = h("div", { class: "sl-panel", "data-testid": "shortlist-panel" },
    down,
    h("div", { class: "sl-top" },
      h("div", {}, h("span", { class: "sl-k" }, "Monitoring "), h("span", { "data-testid": "monitoring-state" }, "—")),
      h("div", {}, h("span", { class: "sl-k" }, "Auth "), h("span", { "data-testid": "auth-state" }, "—")),
      h("div", {}, h("span", { class: "sl-k" }, "Session "), h("span", { "data-testid": "market-session" }, "—")),
      h("div", {}, h("span", { class: "sl-k" }, "Scan status "), h("span", { "data-testid": "scan-status" }, "—")),
      h("div", {}, h("span", { class: "sl-k" }, "Stage "), h("span", { "data-testid": "stage" }, "—")),
      h("div", {}, h("span", { class: "sl-k" }, "Shortlist scan "), h("span", { "data-testid": "scan-progress" }, "—")),
      h("div", {}, h("span", { class: "sl-k" }, "Last quote "), h("span", { "data-testid": "last-quote" }, "—")),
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

function cleanReasonText(v) {
  const s = label(v);
  return s.replace(/https?:\/\/([^/\s]+)[^\s]*/gi, (_m, host) => host);
}

  function renderRows() {
    slots.shortlist.replaceChildren(!rows ? stateMsg("loading", "Loading…") : !rows.length ? stateMsg("empty", "No shortlist for this horizon yet.") :
      h("table", { class: "ws-table" },
        h("thead", {}, h("tr", {}, ["#", "Symbol", "Score", "Status", "Freshness", "Research", "Reason"].map((t) => h("th", { scope: "col" }, t)))),
        h("tbody", {}, rows.map((r) => {
          const ts = r.published_at ?? r.updated_at;
          const researchTxt = r.research ? fmtResearch(r.research) : (ts ? `Published ${fmtTime(ts)} IST` : "—");
          return h("tr", { "data-testid": "shortlist-row", "data-freshness": r.freshness ?? "UNAVAILABLE" },
            h("td", {}, r.rank ?? "—"),
            h("td", {}, r.symbol
              ? h("a", { href: "#ai-research", onclick: () => selectSymbol(r.symbol) }, h("strong", {}, r.symbol))
              : h("strong", {}, "—"), r.name ? h("span", { class: "sl-name" }, ` ${r.name}`) : null),
            h("td", {}, r.score == null ? "UNAVAILABLE" : fmtNum(r.score, 1)),
            h("td", {}, label(r.status)),
            h("td", {}, badge(r.freshness ?? "UNAVAILABLE", FRESH_KIND[r.freshness] ?? "")),
            h("td", { class: "sl-reason" }, researchTxt),
            h("td", { class: "sl-reason" }, (Array.isArray(r.reasons) && r.reasons.length ? r.reasons.join("; ") : r.reason) || "—"));
        }))));
  }

  function render(t) {
    const p = t.pipeline || {}, s1 = t.stage1 || {}, nx = t.next || {}, lo = t.last_ok || {}, sp = t.speed || {};
    const up = t.usage?.upstox || {};
    put("monitoring-state", label(t.monitoring?.state ?? "UNAVAILABLE") + (t.monitoring?.gaps?.length ? ` (${t.monitoring.gaps.length} gap${t.monitoring.gaps.length > 1 ? "s" : ""})` : ""));
    const authParts = [up.token_status, up.websocket].filter(Boolean).map(label);
    put("auth-state", authParts.length ? authParts.join(" · ") : "—");
    const segEntries = up.segments && typeof up.segments === "object" ? Object.entries(up.segments).map(([k, v]) => `${k.replace("_EQ", "")} ${label(v)}`) : [];
    put("market-session", segEntries.length ? segEntries.join(", ") : (p.window ? label(p.window) : "—"));
    put("scan-status", label(p.scan_status ?? (p.stage === "RUNNING" || p.stage === "STAGE1" ? "RUNNING" : "QUEUED")));
    put("stage", `${label(p.stage ?? "UNAVAILABLE")}${p.window ? ` · ${label(p.window)}` : ""}${t.current ? ` · ${t.current}` : ""}${p.modes?.length ? ` · ${p.modes.join(", ")}` : ""}`);
    put("scan-progress", s1.universe == null ? "UNAVAILABLE" : `${s1.scanned ?? 0} scanned, ${s1.remaining ?? 0} remaining of ${s1.universe}`);
    const lastQ = up.last_rest_quote_at || up.last_tick || lo.positions_at;
    put("last-quote", lastQ ? fmtTime(lastQ) : "None");
    put("next-reassessment", nx.reassessment_at ? fmtTime(nx.reassessment_at) : "—");
    const refreshParts = [];
    if (lo.cycle_at) refreshParts.push(`cycle ${fmtTime(lo.cycle_at)}`);
    if (lo.positions_at) refreshParts.push(`positions ${fmtTime(lo.positions_at)}`);
    if (t.resident?.built_at) refreshParts.push(`resident ${fmtTime(t.resident.built_at)}`);
    for (const [k, v] of Object.entries(lo)) {
      if (k !== "cycle_at" && k !== "positions_at" && v) refreshParts.push(`${label(k)} ${fmtTime(v)}`);
    }
    put("last-refresh", refreshParts.join(" · ") || "—");

    slots.tracked.replaceChildren(h("p", { class: "sl-k" }, `${t.tracked?.count ?? 0} tracked`),
      list(t.tracked?.items, (i) => {
        const uniq = [...new Set((i.reasons || []).map(cleanReasonText))];
        return h("li", { "data-testid": "tracked-item" }, h("strong", {}, i.symbol), ` ${uniq.join(", ") || "no reason recorded"}`);
      }, "Nothing tracked."));

    const cur = t.ai?.current;
    slots.ai.replaceChildren(cur ? h("div", {}, h("p", {}, `${cur.symbol ?? "—"} · ${label(cur.horizon)} · ${cur.research_id ?? ""}`),
      h("ul", { class: "sl-list" }, (cur.roles || []).map((r) => h("li", { "data-testid": `ai-role-${r.role}` }, `${label(r.role)}: `, badge(label(r.state), r.state === "done" ? "pos" : r.state === "failed" ? "neg" : "info"))))) : stateMsg("empty", "No AI task running."));

    slots.decisions.replaceChildren(list(t.decisions, (d) => h("li", { "data-testid": "decision-item" }, h("strong", {}, d.symbol), ` ${label(d.horizon)} `, badge(label(d.outcome), d.outcome === "BLOCKED" ? "neg" : d.outcome === "ENGINE_ELIGIBLE" ? "pos" : ""), ` ${(d.reasons || []).join("; ")}`), "No decisions yet."));

    const dataObj = t.data || {};
    const dataItems = [];
    if (dataObj.universe && typeof dataObj.universe === "object") {
      const u = dataObj.universe;
      dataItems.push(h("li", {}, `Universe: ${u.eligible ?? "—"} eligible / ${u.total ?? "—"} active NSE+BSE (${u.restricted ?? 0} restricted series)`));
    }
    if (dataObj.bars && typeof dataObj.bars === "object") {
      const b = dataObj.bars;
      dataItems.push(h("li", {}, `Historical cached bars (${b.source || "HISTORICAL_CACHE"}): ${b.fresh ?? "—"} fresh, ${b.stale ?? "—"} stale, ${b.missing ?? "—"} missing (latest ${b.latest_session || "—"})`));
    }
    if (dataObj.quotes && typeof dataObj.quotes === "object") {
      const qd = dataObj.quotes;
      dataItems.push(h("li", {}, `Live quotes (${qd.source || "UNAVAILABLE"}): ${qd.fresh ?? "—"} live, ${qd.stale ?? "—"} stale, ${qd.failed ?? "—"} failed, ${qd.unavailable ?? "—"} unavailable`));
    }
    if (dataObj.reference && typeof dataObj.reference === "object" && Object.keys(dataObj.reference).length) {
      const ref = dataObj.reference;
      dataItems.push(h("li", {}, `Archive reference: NSE ${ref.NSE || "—"}, BSE ${ref.BSE || "—"}`));
    }
    const reserved = new Set(["bars", "quotes", "universe", "reference", "quotes_failed"]);
    for (const [k, v] of Object.entries(dataObj)) {
      if (!reserved.has(k) && v && typeof v === "object") {
        dataItems.push(h("li", {}, `${label(k)}: ${v?.fresh ?? "—"} fresh, ${v?.stale ?? "—"} stale, ${v?.unavailable ?? "—"} unavailable`));
      }
    }
    slots.data.replaceChildren(dataItems.length ? h("ul", { class: "sl-list" }, dataItems) : stateMsg("empty", "No data summary yet."));
    slots.speed.textContent = `${sp.instruments_per_s == null ? "—" : fmtNum(sp.instruments_per_s, 1)} instruments/s · ${sp.reviews_per_h == null ? "—" : fmtNum(sp.reviews_per_h, 1)} reviews/h · ETA ${sp.eta_s == null ? "unavailable" : `${Math.round(sp.eta_s)} s`}`;

    const u = t.usage || {};
    slots.usage.replaceChildren(...["upstox", "ai", "resources"].map((k) => h("p", {}, h("span", { class: "sl-k" }, `${label(k)} `), kv(u[k]).join(" · ") || "unavailable")));

    slots.delays.replaceChildren(list(t.delays, (d) => h("li", { "data-testid": "delay-item" }, h("strong", {}, d.code), ` ${d.message ?? ""}`, d.since ? ` since ${fmtTime(d.since)}` : ""), "No delays."));
    slots.blocked.replaceChildren(list(t.blocked, (b) => h("li", { "data-testid": "blocked-item" }, h("strong", {}, b.symbol), ` ${label(b.horizon)}: ${(b.reasons || []).join("; ")}`), "Nothing blocked."));
  }

  async function refresh() {
    if (dead) return;
    ctrl?.abort();
    const myCtrl = new AbortController();
    ctrl = myCtrl;
    const hz = horizon;
    const since = revisions[hz] || 0;
    try {
      const telPromise = pendingInit ? Promise.resolve(pendingInit) : fetchJson("/api/shortlist/telemetry", { signal: myCtrl.signal });
      pendingInit = null;
      const [t, l] = await Promise.all([telPromise, fetchJson(`/api/shortlist?horizon=${hz}&since=${since}`, { signal: myCtrl.signal })]);
      if (dead || myCtrl.signal.aborted) return;
      if (hz === horizon) {
        if (Array.isArray(l)) {
          rows = l;
          rowsByHorizon[hz] = rows;
          renderRows();
        } else {
          const rev = l?.revision ?? 0;
          const nextRows = l?.rows || [];
          if (rev !== since || !(hz in rowsByHorizon)) {
            revisions[hz] = rev;
            rows = nextRows.length || !(hz in rowsByHorizon) ? nextRows : rowsByHorizon[hz];
            rowsByHorizon[hz] = rows;
            renderRows();
          } else if (rows !== rowsByHorizon[hz]) {
            rows = rowsByHorizon[hz];
            renderRows();
          }
        }
      }
      render(t);
      down.hidden = true;
    } catch (err) {
      if (err?.name === "AbortError") return;
      if (!dead) down.hidden = false; // keep the last rows
    }
  }

  renderRows();
  Promise.resolve(fetchJson("/api/shortlist/wake", { method: "POST" })).catch(() => {});
  refresh();
  stopPoll = poll("shortlist-panel", refresh, pollMs, ["home", "mission"]); // registerPoller skips hidden tabs
  return { refresh, destroy() { dead = true; ctrl?.abort(); stopPoll?.(); root.replaceChildren(); } };
}
