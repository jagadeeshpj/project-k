import { h, panel, table, metric, badge, stateMsg, tabs, subview, onView, poll, safeRead, selectSymbol, fmtNum, fmtPct, fmtTime, tone } from "/assets/ws/ui.js";
import { radarNews, trackReason } from "/assets/ws/news-ui.js";

const VIEWS = [["ranked", "Ranked"], ["tracking", "Tracking"], ["momentum", "Momentum"], ["volume", "Volume"], ["breakouts", "Breakouts"],
  ["sectors", "Sectors"], ["events", "Events"], ["news", "News"], ["ipos", "IPOs"], ["watchlists", "Watchlists"]];
// Older/handover sub-routes with no tab of their own: funnel counts live in the coverage header above Ranked.
const ALIAS = { funnel: "ranked", "long-term": "ranked", governance: "events" };
const BOARD = { ranked: "preliminary", momentum: "gainers", volume: "volume" }; // /api/opportunities?view=
const PAGE_SIZE = 50;
const OUTCOME_KIND = { APPROVED: "pos", WATCHLIST: "info", REJECTED: "neg", INSUFFICIENT_DATA: "warn" };
const SCAN_KIND = { COMPLETED: "pos", RUNNING: "info", QUEUED: "", PARTIAL: "warn", FAILED: "neg" };
const outcomeLabel = (v) => v ? String(v).replaceAll("_", " ") : "WATCHLIST";
const ui = { sort: { key: "rank", dir: 1 }, filter: "", pill: "all", page: 0, total: 0, rows: [], tracked: new Map(), trackFor: null, notice: null, lastCov: null };
let shell, filterTimer = null, boardCtrl = null, covCtrl = null, lastNav = { key: "", at: 0 };

const cell = (v) => (v == null || v === "" ? "—" : v);
const post = async (path, body) => {
  const r = await fetch(`/api/${path}`, { method: body ? "POST" : "DELETE", headers: { "content-type": "application/json" }, body: body && JSON.stringify(body) });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(typeof j.detail === "string" ? j.detail : "Request failed");
  return j;
};

function build(root) {
  shell = { tabs: h("div"), coverage: h("div"), form: h("div"), body: h("div") };
  // header skeleton paints with the first frame (LCP); real rows replace it as data lands
  shell.body.append(h("table", { class: "ws-table radar-table" }, h("thead", {}, h("tr", {}, COLS.map(c => h("th", { class: c.num ? "num" : null, scope: "col" }, c.label)))),
    h("tbody", {}, h("tr", {}, h("td", { colspan: COLS.length }, "Loading ranked opportunities. Rows appear here as soon as the latest discovery snapshot arrives; nothing is estimated.")))));
  root.replaceChildren(h("h1", { class: "sr-only" }, "Opportunity Radar"), shell.tabs, shell.coverage, shell.form, shell.body);
}

// ---- coverage header: discovery coverage + opportunity board counts ----
function renderCoveragePanel(discData, boardData, blockedData) {
  const c = discData?.coverage || {}, b = boardData?.coverage || {};
  const scanStatus = b.scan_status || c.scan_status || (c.eligible && c.scanned >= c.eligible ? "COMPLETED" : c.scanned > 0 ? "PARTIAL" : "QUEUED");
  const dataMode = (b.source === "SESSION" || (c.fresh > 0 && c.market_phase === "OPEN"))
    ? ["LIVE", "pos"]
    : (b.source === "HISTORICAL" || b.scanned > 0 || c.stale > 0)
      ? ["HISTORICAL / CACHED", "warn"]
      : ["NO DATA", ""];
  const eligible = b.eligible ?? c.eligible ?? 0;
  const attempted = b.attempted ?? c.scanned ?? 0;
  const pct = eligible > 0 ? Math.min(100, Math.round((attempted / eligible) * 100)) : 0;
  const m = [["Universe", c.universe], ["Eligible", c.eligible], ["Attempted", c.scanned], ["Fresh", c.fresh], ["Stale", c.stale],
    ["Unavailable", c.unavailable], ["Board screened", b.scanned], ["Researched", b.reviewed], ["Qualified", b.ranked], ["Blocked / held", blockedData?.total]];
  const covTotal = (c.fresh || 0) + (c.stale || 0) + (c.unavailable || 0);
  const segPct = (n) => (covTotal > 0 && n > 0 ? `${(100 * n / covTotal).toFixed(1)}%` : "0%");
  shell.coverage.replaceChildren(panel("Coverage", [
    h("div", { class: "radar-status-row", style: "display:flex;align-items:center;gap:10px;margin-bottom:8px;flex-wrap:wrap" },
      badge(scanStatus, SCAN_KIND[scanStatus] ?? ""),
      badge(dataMode[0], dataMode[1]),
      eligible > 0 ? h("span", { style: "display:inline-flex;align-items:center;gap:6px" },
        h("progress", { max: 100, value: pct, "aria-label": `Scan progress ${pct}%` }),
        `${pct}% (${fmtNum(attempted, 0)} / ${fmtNum(eligible, 0)})`) : null),
    covTotal > 0 ? h("div", { class: "radar-cov-bar", role: "img", "aria-label": `Fresh ${c.fresh || 0}, Stale ${c.stale || 0}, Unavailable ${c.unavailable || 0}` },
      h("i", { class: "fresh", style: `width:${segPct(c.fresh)}`, title: `Fresh: ${c.fresh || 0}` }),
      h("i", { class: "stale", style: `width:${segPct(c.stale)}`, title: `Stale: ${c.stale || 0}` }),
      h("i", { class: "miss", style: `width:${segPct(c.unavailable)}`, title: `Unavailable: ${c.unavailable || 0}` })) : null,
    h("div", { class: "ws-metrics" }, m.map(([l, v]) => metric(l, v == null ? "—" : fmtNum(v, 0)))),
    h("p", { class: "radar-note" }, [
      c.snapshot_at ? `Discovery snapshot ${fmtTime(c.snapshot_at)} (${cell(c.market_phase)})` : "No discovery snapshot yet; counts stay at zero until a scan runs.",
      b.reference ? `Historical ref: ${b.reference}` : null,
      b.source ? `Source: ${b.source}` : null,
    ].filter(Boolean).join(" · "))]));
}

async function loadCoverage(reuseBoard = null) {
  covCtrl?.abort();
  covCtrl = new AbortController();
  const [d, board, blocked] = await Promise.all([
    safeRead("discovery"),
    reuseBoard ? Promise.resolve({ data: reuseBoard }) : safeRead("opportunities?view=preliminary&limit=1"),
    safeRead("opportunities?view=rejected&limit=1"),
  ]);
  if (covCtrl.signal.aborted) return;
  if (d.error && board.error) return shell.coverage.replaceChildren(panel("Coverage", stateMsg("unavailable", `Coverage unavailable: ${d.error}`)));
  ui.lastCov = { d: d.data, board: board.data, blocked: blocked.data };
  renderCoveragePanel(d.data, board.data, blocked.data);
}

// ---- tracking ----
async function loadTracked() {
  const r = await safeRead("tracking", { refresh: true });
  if (!r.error) ui.tracked = new Map(r.data.items.map(i => [i.symbol, i]));
  return r;
}
function renderForm() {
  const sym = ui.trackFor;
  if (!sym) return shell.form.replaceChildren(ui.notice ? stateMsg("error", ui.notice) : "");
  const input = h("input", { id: "radar-reason", type: "text", maxlength: 500, required: true, placeholder: "Why track this stock?", "aria-label": `Reason for tracking ${sym}`, style: "flex:1;min-width:200px" });
  const form = h("form", { class: "radar-form", onsubmit: async (e) => {
    e.preventDefault();
    try { await post("tracking", { symbol: sym, reason: input.value }); ui.trackFor = null; ui.notice = null; await loadTracked(); renderForm(); renderBody(); }
    catch (err) { ui.notice = err.message; renderForm(); }
  } }, h("label", { for: "radar-reason" }, `Track ${sym}`), input, h("button", { type: "submit", class: "ws-primary" }, "Save"),
    h("button", { type: "button", onclick: () => { ui.trackFor = null; ui.notice = null; renderForm(); } }, "Cancel"));
  shell.form.replaceChildren(panel("Track instrument", [form, ui.notice ? stateMsg("error", ui.notice) : null]));
  input.focus();
}
const trackButton = (sym) => ui.tracked.has(sym) ? badge("Tracked", "info")
  : h("button", { type: "button", onclick: (e) => { e.stopPropagation(); ui.trackFor = sym; ui.notice = null; renderForm(); } }, "Track");

function trackingView() {
  const rows = [...ui.tracked.values()];
  return panel("Tracked instruments", table([
    { key: "symbol", label: "Symbol", render: r => symbolButton(r.symbol) }, { key: "reason", label: "Reason" },
    { key: "source", label: "Source" }, { key: "added_at", label: "Added", render: r => fmtTime(r.added_at) },
    { key: "status", label: "Status", render: r => badge(r.status, "info") },
    { key: "x", label: "Action", render: r => h("button", { type: "button", onclick: async () => {
      if (!await window.nexusConfirm("Untrack instrument", `Stop tracking ${r.symbol}?`)) return;
      try { await post(`tracking/${encodeURIComponent(r.symbol)}`); await loadTracked(); renderBody(); } catch (err) { ui.notice = err.message; renderForm(); } } }, `Untrack ${r.symbol}`) },
  ], rows, { empty: "Nothing tracked yet. Use Track on a ranked row and give a reason." }));
}

// ---- ranked / momentum / volume ----
const symbolButton = (sym) => h("button", { type: "button", class: "radar-sym", onclick: (e) => { e.stopPropagation(); selectSymbol(sym); } }, sym);
const reasonOf = (r) => r.reason || r.conclusion || (r.risk_state ? r.risk_state.replaceAll("_", " ").toLowerCase() : null);
const COLS = [
  { key: "rank", label: "Rank", num: true }, { key: "symbol", label: "Symbol", render: r => symbolButton(r.symbol) },
  { key: "technical", label: "Score", num: true, render: r => r.technical == null ? "—" : h("span", { class: "radar-score" },
      h("span", {}, fmtNum(r.technical, 1)),
      h("i", { class: "radar-meter", "aria-hidden": "true" }, h("b", { class: r.technical >= 75 ? "pos" : r.technical >= 60 ? "info" : "", style: `width:${Math.max(0, Math.min(100, r.technical)).toFixed(0)}%` }))) },
  { key: "stage", label: "Outcome / State", render: r => h("span", { class: "radar-state" },
      badge(outcomeLabel(r.outcome), OUTCOME_KIND[r.outcome] ?? ""),
      r.stage ? h("small", { style: "margin-left:6px;opacity:0.8" }, r.stage) : null) },
  { key: "why", label: "Reason", render: r => cell(reasonOf(r)) },
  { key: "sector", label: "Sector", render: r => cell(r.sector) },
  { key: "change", label: "Change", num: true, render: r => h("span", { class: tone(r.change) }, fmtPct(r.change)) },
  { key: "observed_at", label: "Last update", render: r => fmtTime(r.observed_at) },
  { key: "act", label: "Actions", render: r => h("span", { class: "radar-actions" }, trackButton(r.symbol),
      h("a", { href: "#guardian", onclick: () => { selectSymbol(r.symbol); window.dispatchEvent(new CustomEvent("nexus:trade-ticket", { detail: { symbol: r.symbol } })); } }, "Ticket"),
      h("a", { href: "#research-terminal", onclick: () => selectSymbol(r.symbol) }, "Research"), h("a", { href: "#decisions", onclick: () => selectSymbol(r.symbol) }, "Decisions")) },
];
const PILLS = [
  ["all", "All", () => true],
  ["approved", "Approved", (r) => r.outcome === "APPROVED"],
  ["watchlist", "Watchlist", (r) => (r.outcome || "WATCHLIST") === "WATCHLIST"],
  ["high", "Top \u226570", (r) => (r.technical ?? 0) >= 70],
  ["gainers", "Gainers", (r) => (r.change ?? 0) > 0],
];
function sorted() {
  const { key, dir } = ui.sort, q = ui.filter.trim().toLowerCase();
  const pillFn = (PILLS.find(([id]) => id === ui.pill) || PILLS[0])[2];
  const val = (r) => key === "why" ? reasonOf(r) : r[key];
  return ui.rows.filter(r => pillFn(r) && (!q || [r.symbol, r.name, r.stage, reasonOf(r), r.sector].some(v => String(v ?? "").toLowerCase().includes(q))))
    .sort((a, b) => { const x = val(a), y = val(b); if (x == null) return y == null ? 0 : 1; if (y == null) return -1; return (typeof x === "number" ? x - y : String(x).localeCompare(String(y))) * dir; });
}
function renderTable() {
  const rows = sorted();
  const el = ui.tableEl;
  if (!rows.length) return el.replaceChildren(stateMsg("empty", ui.rows.length ? "No rows match the filter." : "No ranked opportunities yet. The scanner has nothing to rank until a discovery snapshot exists."));
  el.replaceChildren(h("table", { class: "ws-table radar-table" },
    h("thead", {}, h("tr", {}, COLS.map(c => h("th", { class: c.num ? "num" : null, scope: "col", "aria-sort": ui.sort.key === c.key ? (ui.sort.dir > 0 ? "ascending" : "descending") : null },
      c.key === "act" ? c.label : h("button", { type: "button", class: "radar-sort", onclick: () => { ui.sort = { key: c.key, dir: ui.sort.key === c.key ? -ui.sort.dir : 1 }; renderTable(); } }, c.label))))),
    h("tbody", {}, rows.map(r => h("tr", { class: "radar-row", onclick: () => selectSymbol(r.symbol) }, COLS.map(c => h("td", { class: c.num ? "num" : null }, c.render ? c.render(r) : cell(r[c.key]))))))));
}
async function boardView(view) {
  boardCtrl?.abort();
  const ctrl = new AbortController();
  boardCtrl = ctrl;
  const offset = ui.page * PAGE_SIZE;
  const q = ui.filter.trim();
  const params = new URLSearchParams({ view: BOARD[view], limit: String(PAGE_SIZE) });
  if (offset > 0) params.set("offset", String(offset));
  if (q) params.set("q", q);
  let data;
  try {
    const resp = await fetch(`/api/opportunities?${params}`, { signal: ctrl.signal, cache: "no-store" });
    const body = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(typeof body.detail === "string" ? body.detail : `Request failed (${resp.status})`);
    data = body;
  } catch (err) {
    if (ctrl.signal.aborted) return ui.tableEl?.closest?.(".ws-panel") || stateMsg("loading", "Loading…");
    return panel("Opportunities", stateMsg("error", `Opportunity board unavailable: ${err.message}`));
  }
  if (ctrl.signal.aborted) return ui.tableEl?.closest?.(".ws-panel") || stateMsg("loading", "Loading…");
  ui.total = data.total ?? 0;
  ui.rows = (data.rows || []).map((x, i) => ({ ...x, rank: offset + i + 1 }));
  if (view === "ranked" && ui.lastCov) {
    ui.lastCov = { ...ui.lastCov, board: data };
    renderCoveragePanel(ui.lastCov.d, data, ui.lastCov.blocked);
  }
  const filter = h("input", {
    type: "search", placeholder: "Filter symbol, state, reason", "aria-label": "Filter opportunities", value: ui.filter,
    oninput: (e) => {
      ui.filter = e.target.value;
      clearTimeout(filterTimer);
      renderTable();
      filterTimer = setTimeout(() => { ui.page = 0; renderBody(); }, 200);
    },
  });
  const pillsEl = h("div", { class: "radar-pills", role: "group", "aria-label": "Quick filters" });
  const paintPills = () => pillsEl.replaceChildren(...PILLS.map(([id, label]) =>
    h("button", { type: "button", class: "radar-pill", "aria-pressed": String(ui.pill === id), onclick: () => { ui.pill = id; paintPills(); renderTable(); } }, label)));
  paintPills();
  const toolbar = h("div", { class: "radar-toolbar" }, filter, pillsEl);
  ui.tableEl = h("div");
  renderTable();
  const totalPages = Math.max(1, Math.ceil(ui.total / PAGE_SIZE));
  const pager = h("div", { class: "panel-toolbar", style: "display:flex;align-items:center;gap:8px;margin-top:8px" },
    h("button", { type: "button", disabled: ui.page <= 0, onclick: () => { ui.page = Math.max(0, ui.page - 1); renderBody(); } }, "Previous"),
    h("span", {}, ui.total ? `${offset + 1}–${offset + ui.rows.length} of ${fmtNum(ui.total, 0)} (page ${ui.page + 1}/${totalPages})` : "0 matches"),
    h("button", { type: "button", disabled: offset + PAGE_SIZE >= ui.total, onclick: () => { ui.page += 1; renderBody(); } }, "Next"));
  const disclaimer = view === "ranked"
    ? "Preliminary rankings are not approved trade signals. Only unanimous 5-specialist consensus plus Risk Guardian approval produces APPROVED."
    : "";
  return panel(`Ranked opportunities (${fmtNum(ui.total, 0)} total)`, [
    toolbar,
    disclaimer ? h("p", { class: "radar-note" }, disclaimer) : null,
    ui.tableEl,
    pager,
    h("p", { class: "radar-note" }, `Source: ${cell(data.coverage?.source)}. Scan status: ${cell(data.coverage?.scan_status)}. Sector is shown only where the board supplies it.`),
  ]);
}

// ---- other sub-views: real endpoint or honest unavailable ----
const simple = (title, path, cols, pick, empty) => async () => {
  const r = await safeRead(path);
  if (r.error) return panel(title, stateMsg("unavailable", `${title} unavailable: ${r.error}`));
  return panel(title, table(cols, pick(r.data), { empty }));
};
const views = {
  breakouts: async () => panel("Breakouts", stateMsg("unavailable", "No breakout scanner endpoint exists in the backend yet, so nothing is shown rather than guessing. Momentum and Volume cover the nearest signals.")),
  sectors: async () => {
    const r = await safeRead("scanner/sector-summary");
    if (r.error) return panel("Sectors", stateMsg("unavailable", `Sector summary unavailable: ${r.error}`));
    return panel(`Sectors (${r.data.source})`, [table([
      { key: "sector", label: "Sector" }, { key: "instrument_count", label: "Instruments", num: true }, { key: "advancing", label: "Adv", num: true }, { key: "declining", label: "Dec", num: true },
      { key: "avg_change_pct", label: "Avg change", num: true, render: s => h("span", { class: tone(s.avg_change_pct) }, fmtPct(s.avg_change_pct)) },
      { key: "top_gainer", label: "Top gainer", render: s => s.top_gainer ? `${s.top_gainer.symbol} ${fmtPct(s.top_gainer.change_pct)}` : "—" }],
      r.data.rows, { empty: (r.data.data_warnings || [])[0] || "No sector data yet." })]);
  },
  events: simple("Corporate events", "intelligence/events?sort=score", [
    { key: "symbol", label: "Symbol", render: e => symbolButton(e.symbol) }, { key: "category", label: "Category" }, { key: "title", label: "Event" },
    { key: "materiality", label: "Materiality", num: true }, { key: "published_at", label: "Published", render: e => fmtTime(e.published_at) }], d => d.slice(0, 50), "No verified corporate events recorded."),
  news: async () => radarNews({ tracked: ui.tracked, onSymbol: selectSymbol, track: async (sym, story) => {
    try { await post("tracking", { symbol: sym, reason: trackReason(story) }); ui.notice = null; await loadTracked(); } catch (err) { ui.notice = err.message; }
    renderForm(); renderBody(); } }),
  ipos: simple("IPOs", "investment/ipos?status=upcoming", [
    { key: "company_name", label: "Company" }, { key: "issue_type", label: "Type" }, { key: "bidding_start_date", label: "Opens" },
    { key: "bidding_end_date", label: "Closes" }, { key: "maximum_price", label: "Max price", num: true, render: i => fmtNum(i.maximum_price) }], d => d.rows || [], "No upcoming IPOs reported."),
  watchlists: simple("Watchlists", "watchlists", [
    { key: "name", label: "Name" }, { key: "list_type", label: "Type" }, { key: "members", label: "Members", num: true }, { key: "updated_at", label: "Updated", render: w => fmtTime(w.updated_at) }],
    d => d, "No watchlists yet. Create one in Classic views."),
  tracking: async () => { const r = await loadTracked(); return r.error ? panel("Tracked instruments", stateMsg("unavailable", `Tracking unavailable: ${r.error}`)) : trackingView(); },
};

let current;
async function renderBody() {
  const id = current;
  shell.tabs.replaceChildren(tabs("radar", VIEWS, id));
  const node = await (BOARD[id] ? boardView(id) : (views[id] || views.ranked)());
  if (id === current) shell.body.replaceChildren(node);
}
async function refresh(full) {
  const reuse = current === "ranked" && ui.lastCov?.board ? ui.lastCov.board : null;
  if (full) await Promise.all([loadCoverage(reuse), loadTracked()]);
  await renderBody();
}

onView("radar", async (root) => {
  if (!shell || !root.contains(shell.body)) build(root);
  const sub = subview("ranked");
  const next = VIEWS.some(([v]) => v === sub) ? sub : ALIAS[sub] || "ranked";
  if (next !== sub) history.replaceState(null, "", `#radar/${next}`); // URL and tab label say what is shown
  const key = `${next}`;
  if (key === lastNav.key && Date.now() - lastNav.at < 400) return;
  lastNav = { key, at: Date.now() };
  if (next !== current) ui.page = 0;
  current = next;
  await refresh(true);
});
// ponytail: poll skips re-render while typing in the filter or the track form
poll("radar-coverage", () => { if (shell && !document.activeElement?.closest?.("#ws-radar input")) refresh(true); }, 20000, "radar");
