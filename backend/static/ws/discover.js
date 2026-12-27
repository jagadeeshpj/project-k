import { h, panel, table, metric, badge, stateMsg, subview, onView, poll, selectSymbol, fmtNum, fmtPct, fmtTime, updatedTag, tone, NexusStore } from "/assets/ws/ui.js";
import { radarNews, trackReason } from "/assets/ws/news-ui.js";

// Unified DISCOVER workspace (#discover; keeps #radar/* compatibility routes intact).
// Consolidates Opportunity Radar, Market Scanner, Research leaderboard, Watchlists, Momentum/Volume,
// Sectors, Order Flow, Order Blocks, IPOs, Corporate Events, and News into one toolbar + one table.
// Strictly read-only discovery except Tracking add/remove and Start Research drawer (no trading actions).

const PAGE_SIZE = 50;
const CACHE_TTL_MS = 15000;
const POLL_MS = 20000;
const BOARD_VIEW = { ranked: "preliminary", momentum: "gainers", volume: "volume" };
const SUBVIEW_ALIASES = { funnel: "ranked", "long-term": "ranked", governance: "events" };
const LENSES = [
  ["ranked", "Ranked"],
  ["momentum", "Momentum"],
  ["volume", "Volume"],
  ["watchlist", "Watchlist"],
  ["tracking", "Tracking"],
  ["sectors", "Sectors"],
  ["ipos", "IPOs"],
  ["events", "Corporate events"],
  ["news", "News"],
  ["breakouts", "Breakouts"],
];
const OUTCOME_KIND = { APPROVED: "pos", WATCHLIST: "info", REJECTED: "neg", INSUFFICIENT_DATA: "warn" };
const SCAN_KIND = { COMPLETED: "pos", RUNNING: "info", QUEUED: "", PARTIAL: "warn", FAILED: "neg" };
const OB_KIND = { IN_ZONE: "pos", RETESTED_HELD: "info", UNTESTED: "warn", MITIGATED: "neg" };
const SRC_KIND = { LIVE: "pos", LIVE_TAPE: "pos", REST_OBSERVED: "pos", SIMULATED: "info", HISTORICAL: "warn", LAST_OBSERVED: "warn", STALE: "warn", UNAVAILABLE: "neg" };

const cache = new Map();
const S = {
  lens: "ranked",
  q: "",
  horizon: "all",
  direction: "all",
  freshness: "all",
  sector: "",
  liquidity: "all",
  outcome: "all",
  watchlistId: "",
  showFlow: false,
  showBlocks: false,
  ofMode: "best_setup",
  ofInterval: "5m",
  sort: { key: "rank", dir: 1 },
  page: 0,
  total: 0,
  rows: [],
  boardCov: null,
  discCov: null,
  tracked: new Map(),
  watchlists: [],
  wlMembers: null, // Set of uppercase symbols when watchlist filter chosen
  flowMap: new Map(),
  flowMeta: null,
  blockMap: new Map(),
  blockMeta: null,
  sectors: [],
  selectedSymbols: new Set(),
  trackFor: null,
  notice: null,
  researchRun: null,
  activeJobs: [],
};

let shell = null;
let boardCtrl = null;
let boardInFlight = null;
let lastView = { key: "", at: 0 };
let lastRefreshAt = 0;
let searchTimer = null;
let lastColKey = "";
let researchDrawer = null;
let rFields = null;

const cell = (v) => (v == null || v === "" ? "—" : v);
const symBase = (sym) => String(sym || "").replace(/^(NSE|BSE):/i, "").toUpperCase();
const exchangeOf = (r) => r.exchange || (String(r.symbol || "").startsWith("BSE:") ? "BSE" : "NSE");
const outcomeLabel = (v) => (v ? String(v).replaceAll("_", " ") : "WATCHLIST");
const fmtTurnover = (v) => {
  if (v == null || Number.isNaN(+v)) return "—";
  const cr = +v / 1e7;
  return cr >= 1 ? `₹${fmtNum(cr, 1)}Cr` : `₹${fmtNum(+v / 1e5, 1)}L`;
};
const fmtVol = (v) => (v == null || Number.isNaN(+v) ? "—" : (+v >= 1e6 ? `${(+v / 1e6).toFixed(2)}M` : (+v >= 1e3 ? `${(+v / 1e3).toFixed(1)}K` : String(v))));

async function cachedJson(path, { ttl = CACHE_TTL_MS, force = false, signal } = {}) {
  const ex = NexusStore.getExchange();
  const key = `${ex}|${path}`;
  const hit = cache.get(key);
  if (!force && hit && Date.now() - hit.at < ttl) return hit.data;
  const r = await fetch(`/api/${path}`, { cache: "no-store", signal });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(typeof data.detail === "string" ? data.detail : `Request failed (${r.status})`);
  cache.set(key, { at: Date.now(), data });
  return data;
}

async function postJson(path, body, method = body === undefined ? "DELETE" : "POST") {
  const r = await fetch(`/api/${path}`, {
    method,
    cache: "no-store",
    ...(body !== undefined ? { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) } : {}),
  });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) {
    const d = data?.detail;
    throw new Error(Array.isArray(d) ? d.map((e) => e.msg).join(". ") : typeof d === "string" ? d : `Request failed (${r.status})`);
  }
  return data;
}

// ---- Coverage strip (strictly 6 KPI tiles) ----
function renderCoverage() {
  const c = S.discCov?.coverage || {};
  const b = S.boardCov || {};
  const scanStatus = b.scan_status || c.scan_status || (c.eligible && c.scanned >= c.eligible ? "COMPLETED" : c.scanned > 0 ? "PARTIAL" : "QUEUED");
  const isSim = b.source === "SIMULATED" || c.source === "SIMULATED";
  const dataMode = isSim
    ? ["SIMULATED", "info"]
    : (b.source === "SESSION" || (c.fresh > 0 && c.market_phase === "OPEN"))
      ? ["LIVE", "pos"]
      : (b.source === "HISTORICAL" || b.scanned > 0 || c.stale > 0 || c.fresh > 0)
        ? ["HISTORICAL / CACHED", "warn"]
        : ["NO DATA", ""];
  const eligible = b.eligible ?? c.eligible ?? 0;
  const attempted = b.attempted ?? c.scanned ?? 0;
  const pct = eligible > 0 ? Math.min(100, Math.round((attempted / eligible) * 100)) : 0;
  const covTotal = (c.fresh || 0) + (c.stale || 0) + (c.unavailable || 0);
  const segPct = (n) => (covTotal > 0 && n > 0 ? `${((100 * n) / covTotal).toFixed(1)}%` : "0%");
  const activeRun = S.activeJobs.find((j) => j.state === "RUNNING");
  const exScope = c.exchange || NexusStore.getExchange();
  const eligScope = c.eligible ?? b.eligible;
  const scopeMismatch = b.ranked != null && eligScope != null && b.ranked > eligScope;

  const tiles = [
    ["Universe", c.universe],
    ["Eligible", eligScope],
    ["Fresh", c.fresh],
    ["Stale", c.stale],
    ["Unavailable", c.unavailable ?? b.unavailable],
    ["Qualified", b.ranked],
  ];

  shell.coverage.replaceChildren(...[
    h("div", { class: "disc-status-row" },
      badge(scanStatus, SCAN_KIND[scanStatus] ?? ""),
      badge(dataMode[0], dataMode[1]),
      eligible > 0 ? h("span", { class: "disc-progress-inline" },
        h("progress", { max: 100, value: pct, "aria-label": `Scan progress ${pct}%` }),
        `${pct}% (${fmtNum(attempted, 0)} / ${fmtNum(eligible, 0)})`) : null,
      activeRun ? badge(`Research running · ${activeRun.id.slice(0, 8)}`, "info") : null,
      h("span", { class: "disc-cov-note" }, [
        exScope ? `Scope: ${exScope}` : null,
        c.snapshot_at ? `Snapshot ${fmtTime(c.snapshot_at)} (${cell(c.market_phase)})` : "No discovery snapshot yet",
        b.reference ? `Ref: ${b.reference}` : null,
        b.source ? `Source: ${b.source}` : null,
        scopeMismatch ? "Qualified uses full board run scope" : null,
      ].filter(Boolean).join(" · ")),
      updatedTag(Date.now(), { label: "Synced", testid: "discover-last-updated" })),
    covTotal > 0 ? h("div", { class: "disc-cov-bar", role: "img", "aria-label": `Fresh ${c.fresh || 0}, Stale ${c.stale || 0}, Unavailable ${c.unavailable || 0}` },
      h("i", { class: "fresh", style: `width:${segPct(c.fresh)}`, title: `Fresh: ${c.fresh || 0}` }),
      h("i", { class: "stale", style: `width:${segPct(c.stale)}`, title: `Stale: ${c.stale || 0}` }),
      h("i", { class: "miss", style: `width:${segPct(c.unavailable)}`, title: `Unavailable: ${c.unavailable || 0}` })) : null,
    h("div", { class: "ws-metrics disc-metrics" }, tiles.map(([l, v]) => metric(l, v == null ? "—" : fmtNum(v, 0)))),
  ].filter(Boolean));
}

// ---- Tracking inline form ----
async function loadTracked(force = false) {
  try {
    const data = await cachedJson("tracking", { ttl: force ? 0 : CACHE_TTL_MS, force });
    S.tracked = new Map((data.items || []).map((i) => [i.symbol, i]));
  } catch { /* keep last known */ }
}

function renderTrackForm() {
  const sym = S.trackFor;
  if (!sym) return shell.form.replaceChildren(S.notice ? stateMsg("error", S.notice) : "");
  const input = h("input", { id: "radar-reason", type: "text", maxlength: 500, required: true, placeholder: "Why track this stock?", "aria-label": `Reason for tracking ${sym}` });
  const form = h("form", {
    class: "disc-form",
    onsubmit: async (e) => {
      e.preventDefault();
      try {
        await postJson("tracking", { symbol: sym, reason: input.value });
        S.trackFor = null;
        S.notice = null;
        await loadTracked(true);
        renderTrackForm();
        if (BOARD_VIEW[S.lens] || S.lens === "watchlist") renderUnifiedBody();
        else renderLensPanel();
      } catch (err) {
        S.notice = err.message;
        renderTrackForm();
      }
    },
  },
    h("label", { for: "radar-reason" }, `Track ${sym}`),
    input,
    h("button", { type: "submit", class: "ws-btn primary" }, "Save"),
    h("button", { type: "button", class: "ws-btn", onclick: () => { S.trackFor = null; S.notice = null; renderTrackForm(); } }, "Cancel"));
  shell.form.replaceChildren(panel("Track instrument", [form, S.notice ? stateMsg("error", S.notice) : null]));
  input.focus();
}

const trackBtn = (sym) => (S.tracked.has(sym)
  ? badge("Tracked", "info")
  : h("button", { type: "button", class: "disc-mini-btn", onclick: (e) => { e.stopPropagation(); S.trackFor = sym; S.notice = null; renderTrackForm(); } }, "Track"));

// ---- Overlay data loaders (Order Flow & Order Blocks) ----
async function loadFlowOverlay(force = false) {
  try {
    const data = await cachedJson(`order-flow/market-flow?mode=${encodeURIComponent(S.ofMode)}&interval=${encodeURIComponent(S.ofInterval)}`, { force });
    S.flowMeta = data;
    const map = new Map();
    for (const grp of [data.bullish, data.bearish, data.neutral]) {
      for (const item of grp || []) map.set(symBase(item.symbol), item);
    }
    S.flowMap = map;
  } catch (err) {
    S.flowMeta = { error: err.message };
    S.flowMap = new Map();
  }
}

async function loadBlocksOverlay(force = false) {
  try {
    const data = await cachedJson(`order-flow/order-blocks?interval=${encodeURIComponent(S.ofInterval)}`, { force });
    S.blockMeta = data;
    const map = new Map();
    for (const blk of data.active || []) {
      const k = symBase(blk.symbol);
      if (!map.has(k)) map.set(k, blk);
    }
    for (const blk of data.excluded || []) {
      const k = symBase(blk.symbol);
      if (!map.has(k)) map.set(k, { ...blk, _excluded: true });
    }
    S.blockMap = map;
  } catch (err) {
    S.blockMeta = { error: err.message };
    S.blockMap = new Map();
  }
}

async function loadWatchlistsLazy() {
  try {
    const list = await cachedJson("watchlists", { ttl: 30000 });
    S.watchlists = Array.isArray(list) ? list : [];
    paintWatchlistOptions();
  } catch { /* keep empty */ }
}

async function loadWatchlistMembers(id) {
  if (!id) { S.wlMembers = null; return; }
  try {
    const wl = await cachedJson(`watchlists/${encodeURIComponent(id)}`, { ttl: 20000 });
    S.wlMembers = new Set((wl.members || []).map((m) => symBase(m.trading_symbol || m.symbol)));
  } catch {
    S.wlMembers = new Set();
  }
}

async function loadSectorsLazy() {
  try {
    const data = await cachedJson("scanner/sector-summary", { ttl: 60000 });
    S.sectors = data.rows || [];
    paintSectorOptions();
  } catch { /* keep empty */ }
}

// ---- Dynamic columns definition ----
function activeColumns() {
  const cols = [
    { key: "sel", label: "✓", noSort: true, render: (r) => h("input", {
      type: "checkbox",
      checked: S.selectedSymbols.has(r.symbol) ? "" : null,
      "aria-label": `Select ${r.symbol} for research`,
      onclick: (e) => {
        e.stopPropagation();
        if (e.target.checked) S.selectedSymbols.add(r.symbol);
        else S.selectedSymbols.delete(r.symbol);
        updateStartResearchLabel();
      },
    }) },
    { key: "rank", label: "#", num: true, render: (r) => String(r.rank) },
    { key: "symbol", label: "Symbol / Company", render: (r) => h("span", { class: "disc-sym-cell" },
      h("span", {},
        h("button", { type: "button", class: "disc-sym-btn", onclick: (e) => { e.stopPropagation(); selectSymbol(r.symbol); location.hash = "#ai-research"; } }, r.symbol),
        r.name ? h("span", { class: "disc-sub" }, r.name) : null)) },
    { key: "exchange", label: "Exch", render: (r) => badge(exchangeOf(r), "") },
    { key: "price", label: "Price", num: true, render: (r) => (r.price == null ? "—" : fmtNum(r.price)) },
    { key: "change", label: "Chg%", num: true, render: (r) => (r.change == null ? "—" : h("span", { class: tone(r.change) === "pos" ? "disc-pos" : tone(r.change) === "neg" ? "disc-neg" : "" }, fmtPct(r.change))) },
    { key: "technical", label: "Score", num: true, render: (r) => r.technical == null ? "—" : h("span", { class: "disc-score" },
      h("span", {}, fmtNum(r.technical, 1)),
      h("i", { class: "disc-meter", "aria-hidden": "true" }, h("b", { class: r.technical >= 75 ? "pos" : r.technical >= 60 ? "info" : r.technical < 40 ? "neg" : "", style: `width:${Math.max(0, Math.min(100, r.technical)).toFixed(0)}%` }))) },
    { key: "volume", label: "Vol / Rel", num: true, render: (r) => (r.volume == null && r.relative_volume == null ? "—"
      : h("span", {}, fmtVol(r.volume), r.relative_volume != null ? h("span", { class: "disc-sub" }, `${fmtNum(r.relative_volume, 1)}×`) : null)) },
    { key: "turnover", label: "Liquidity", num: true, render: (r) => fmtTurnover(r.turnover) },
    { key: "sector", label: "Sector", render: (r) => cell(r.sector) },
  ];

  // Dynamic Order Flow columns — visible ONLY when Order Flow toggle is active
  if (S.showFlow) {
    cols.push(
      { key: "of_conf", label: "Confluence", render: (r) => {
        const f = S.flowMap.get(symBase(r.symbol));
        return f ? badge(f.confluence || "0/0", f.agree >= 4 ? (f.rupee_flow_cr >= 0 ? "pos" : "neg") : "") : h("span", { class: "disc-muted" }, "No F&O flow");
      } },
      { key: "of_strength", label: "Flow strength", num: true, render: (r) => {
        const f = S.flowMap.get(symBase(r.symbol));
        return f?.flow_strength != null ? fmtNum(f.flow_strength, 1) : "—";
      } },
      { key: "of_cvd", label: "CVD", num: true, render: (r) => {
        const f = S.flowMap.get(symBase(r.symbol));
        if (f?.rupee_flow_cr == null) return "—";
        const cls = f.rupee_flow_cr > 0 ? "disc-pos" : f.rupee_flow_cr < 0 ? "disc-neg" : "";
        return h("span", { class: cls }, `${f.rupee_flow_cr > 0 ? "+" : ""}${fmtNum(f.rupee_flow_cr, 2)}Cr`);
      } },
      { key: "of_vwap", label: "VWAP / POC", render: (r) => {
        const f = S.flowMap.get(symBase(r.symbol));
        return f && (f.vwap != null || f.poc != null) ? h("span", { class: "disc-muted" }, `${f.vwap ?? "—"} / ${f.poc ?? "—"}`) : "—";
      } },
    );
  }

  // Dynamic Order Block columns — visible ONLY when Order Blocks toggle is active
  if (S.showBlocks) {
    cols.push(
      { key: "ob_status", label: "Order Block", render: (r) => {
        const b = S.blockMap.get(symBase(r.symbol));
        if (!b) return h("span", { class: "disc-muted" }, "No active OB");
        return badge(`${b.side || ""} ${b.status || "—"}`.trim(), b._excluded ? "" : (OB_KIND[b.status] ?? ""));
      } },
      { key: "ob_retest", label: "Retest / Invalidation", render: (r) => {
        const b = S.blockMap.get(symBase(r.symbol));
        if (!b) return "—";
        const parts = [];
        if (b.distance_pct != null) parts.push(`${fmtNum(b.distance_pct, 2)}% dist`);
        const inv = b.invalidation_level ?? b.invalidation;
        if (inv != null) parts.push(`inv ${fmtNum(inv)}`);
        if (b._excluded) parts.push("excluded");
        return h("span", { class: "disc-muted" }, parts.join(" · ") || "—");
      } },
    );
  }

  cols.push(
    { key: "stage", label: "Research Status", render: (r) => cell(r.stage) },
    { key: "freshness", label: "Freshness", render: (r) => badge(r.freshness || "UNAVAILABLE", SRC_KIND[r.freshness] ?? "") },
    { key: "outcome", label: "Classification", render: (r) => badge(outcomeLabel(r.outcome), OUTCOME_KIND[r.outcome] ?? "") },
    { key: "act", label: "Actions", noSort: true, render: (r) => h("span", { class: "disc-actions" },
      trackBtn(r.symbol),
      h("a", { href: "#ai-research", onclick: (e) => { e.stopPropagation(); selectSymbol(r.symbol); } }, "Research"),
      h("a", { href: "#activity", onclick: (e) => { e.stopPropagation(); selectSymbol(r.symbol); } }, "Activity")) },
  );
  return cols;
}

// ---- Client-side filter + sort (ZERO network requests, in-place tbody update) ----
function filteredRows() {
  const q = S.q.trim().toLowerCase();
  const list = S.rows.filter((r) => {
    if (q && ![r.symbol, r.name, r.sector, r.stage, r.reason, r.conclusion].some((v) => String(v ?? "").toLowerCase().includes(q))) return false;
    if (S.direction === "bullish" && !((r.change ?? 0) > 0 || (S.flowMap.get(symBase(r.symbol))?.rupee_flow_cr ?? 0) > 0)) return false;
    if (S.direction === "bearish" && !((r.change ?? 0) < 0 || (S.flowMap.get(symBase(r.symbol))?.rupee_flow_cr ?? 0) < 0)) return false;
    if (S.freshness === "fresh" && !["LIVE", "REST_OBSERVED"].includes(r.freshness)) return false;
    if (S.freshness === "historical" && !["HISTORICAL", "LAST_OBSERVED", "SIMULATED"].includes(r.freshness)) return false;
    if (S.freshness === "stale" && !["STALE", "UNAVAILABLE", "", null, undefined].includes(r.freshness)) return false;
    if (S.sector && String(r.sector || "").toLowerCase() !== S.sector.toLowerCase()) return false;
    if (S.liquidity === "qualified" && !r.qualified) return false;
    if (S.liquidity === "turnover_1cr" && !((r.turnover ?? 0) >= 1e7)) return false;
    if (S.liquidity === "rvol_1_5" && !((r.relative_volume ?? 0) >= 1.5)) return false;
    if (S.outcome !== "all" && (r.outcome || "WATCHLIST") !== S.outcome) return false;
    if (S.lens === "watchlist") {
      const k = symBase(r.symbol);
      if (S.wlMembers) {
        if (!S.wlMembers.has(k)) return false;
      } else if (!S.tracked.has(r.symbol) && !S.tracked.has(k)) {
        return false;
      }
    }
    return true;
  });

  const { key, dir } = S.sort;
  const val = (r) => {
    if (key === "exchange") return exchangeOf(r);
    if (key === "of_strength") return S.flowMap.get(symBase(r.symbol))?.flow_strength ?? null;
    if (key === "of_cvd") return S.flowMap.get(symBase(r.symbol))?.rupee_flow_cr ?? null;
    if (key === "of_conf") return S.flowMap.get(symBase(r.symbol))?.agree ?? null;
    if (key === "ob_status") return S.blockMap.get(symBase(r.symbol))?.status ?? null;
    return r[key];
  };
  list.sort((a, b) => {
    const x = val(a), y = val(b);
    if (x == null) return y == null ? 0 : 1;
    if (y == null) return -1;
    return (typeof x === "number" ? x - y : String(x).localeCompare(String(y))) * dir;
  });
  return list;
}

function renderUnifiedTable() {
  const cols = activeColumns();
  const colKey = cols.map((c) => c.key).join(",");
  const rows = filteredRows();

  // Only rebuild <table>/<thead> when the column set changes (e.g., Order Flow / Order Blocks toggled)
  if (!shell.tableEl || colKey !== lastColKey) {
    lastColKey = colKey;
    shell.thead = h("thead");
    shell.tbody = h("tbody");
    shell.tableEl = h("table", { class: "ws-table disc-table" }, shell.thead, shell.tbody);
    shell.tableWrap.replaceChildren(shell.tableEl);
  }

  // Update header sort indicators cleanly
  shell.thead.replaceChildren(h("tr", {}, cols.map((c) => h("th", {
    class: c.num ? "num" : null,
    scope: "col",
    "aria-sort": S.sort.key === c.key ? (S.sort.dir > 0 ? "ascending" : "descending") : null,
  }, c.noSort ? c.label : h("button", {
    type: "button",
    class: "disc-sort",
    onclick: () => {
      S.sort = { key: c.key, dir: S.sort.key === c.key ? -S.sort.dir : (c.num && c.key !== "rank" ? -1 : 1) };
      renderUnifiedTable();
    },
  }, c.label)))));

  // Swap tbody in place using a single DocumentFragment
  const frag = document.createDocumentFragment();
  if (!rows.length) {
    const msg = S.rows.length
      ? "No rows match the active filters."
      : S.lens === "watchlist"
        ? "No saved watchlist or tracked instruments matched the current snapshot."
        : "No ranked opportunities yet. The scanner has nothing to rank until a discovery snapshot exists.";
    frag.append(h("tr", {}, h("td", { colspan: cols.length }, stateMsg("empty", msg))));
  } else {
    for (const r of rows) {
      frag.append(h("tr", {
        class: "disc-row",
        dataset: { symbol: r.symbol },
        onclick: () => selectSymbol(r.symbol),
      }, cols.map((c) => h("td", { class: c.num ? "num" : null }, c.render ? c.render(r) : cell(r[c.key])))));
    }
  }
  shell.tbody.replaceChildren(frag);
  renderOverlayNotice();
  renderPager(rows.length);
}

function renderOverlayNotice() {
  if (!S.showFlow && !S.showBlocks) { shell.overlayNote.replaceChildren(); return; }
  const notes = [];
  if (S.showFlow) {
    notes.push(S.flowMeta?.error
      ? `Order Flow unavailable: ${S.flowMeta.error}.`
      : `Order Flow overlay (${S.ofInterval}, ${S.ofMode.replaceAll("_", " ")}, feed ${S.flowMeta?.quote_overall || "UNAVAILABLE"}) covers NSE F&O instruments only; non-F&O rows show "No F&O flow".`);
  }
  if (S.showBlocks) {
    notes.push(S.blockMeta?.error
      ? `Order Blocks unavailable: ${S.blockMeta.error}.`
      : `Order Blocks overlay (${S.ofInterval}, closed-candle only) shows active/excluded zones where detected; others show "No active OB".`);
  }
  notes.push("Preliminary signals only — never BUY ELIGIBLE and never auto-execute trades.");
  shell.overlayNote.replaceChildren(h("div", { class: "disc-overlay-note", role: "note" }, badge("MANUAL REVIEW ONLY", "warn"), notes.join(" ")));
}

function renderPager(shownCount) {
  const offset = S.page * PAGE_SIZE;
  const totalPages = Math.max(1, Math.ceil(S.total / PAGE_SIZE));
  shell.pager.replaceChildren(
    h("span", {}, S.total ? `${offset + 1}–${offset + S.rows.length} of ${fmtNum(S.total, 0)} (showing ${shownCount} after local filters · page ${S.page + 1}/${totalPages})` : "0 matches"),
    h("div", { class: "disc-pager-btns" },
      h("button", { type: "button", class: "ws-btn", disabled: S.page <= 0, onclick: () => { S.page = Math.max(0, S.page - 1); loadBoard(); } }, "Previous"),
      h("button", { type: "button", class: "ws-btn", disabled: offset + PAGE_SIZE >= S.total, onclick: () => { S.page += 1; loadBoard(); } }, "Next")),
  );
}

// ---- Data loaders ----
async function loadBoard({ force = false } = {}) {
  const baseView = S.horizon === "long_term" ? "long_term" : (BOARD_VIEW[S.lens] || "preliminary");
  const offset = S.page * PAGE_SIZE;
  const params = new URLSearchParams({ view: baseView, limit: String(PAGE_SIZE) });
  if (offset > 0) params.set("offset", String(offset));
  if (S.q.trim()) params.set("q", S.q.trim());
  if (S.sector) params.set("sector", S.sector);

  const reqKey = `${NexusStore.getExchange()}|opportunities?${params}`;
  if (boardInFlight?.key === reqKey) return boardInFlight.promise;

  boardCtrl?.abort();
  const ctrl = new AbortController();
  boardCtrl = ctrl;

  const promise = (async () => {
    shell.busy.hidden = false;
    try {
      const tasks = [cachedJson(`opportunities?${params}`, { force, signal: ctrl.signal })];
      if (S.showFlow && (!S.flowMeta || force)) tasks.push(loadFlowOverlay(force));
      if (S.showBlocks && (!S.blockMeta || force)) tasks.push(loadBlocksOverlay(force));
      const [data] = await Promise.all(tasks);
      if (ctrl.signal.aborted || !(BOARD_VIEW[S.lens] || S.lens === "watchlist")) return;
      S.total = data.total ?? 0;
      S.rows = (data.rows || []).map((x, i) => ({ ...x, rank: offset + i + 1 }));
      S.boardCov = data.coverage || S.boardCov;
      shell.altBody.hidden = true;
      shell.unifiedCard.hidden = false;
      renderCoverage();
      renderUnifiedTable();
      paintSectorOptions();
    } catch (err) {
      if (ctrl.signal.aborted || !(BOARD_VIEW[S.lens] || S.lens === "watchlist")) return;
      shell.unifiedCard.hidden = true;
      shell.altBody.hidden = false;
      shell.altBody.replaceChildren(panel("Opportunities", stateMsg("error", `Opportunity board unavailable: ${err.message}`)));
    } finally {
      if (boardCtrl === ctrl) {
        boardCtrl = null;
        boardInFlight = null;
        shell.busy.hidden = true;
      }
    }
  })();

  boardInFlight = { key: reqKey, promise };
  return promise;
}

async function renderUnifiedBody(force = false) {
  shell.altBody.hidden = true;
  shell.unifiedCard.hidden = false;
  await loadBoard({ force });
}

async function renderLensPanel() {
  boardCtrl?.abort();
  boardCtrl = null;
  boardInFlight = null;
  const activeLens = S.lens;
  shell.unifiedCard.hidden = true;
  shell.altBody.hidden = false;
  shell.busy.hidden = false;
  try {
    let node;
    if (S.lens === "tracking") {
      await loadTracked(true);
      const rows = [...S.tracked.values()];
      node = panel("Tracked instruments", table([
        { key: "symbol", label: "Symbol", render: (r) => h("button", { type: "button", class: "disc-sym-btn", onclick: () => { selectSymbol(r.symbol); location.hash = "#ai-research"; } }, r.symbol) },
        { key: "reason", label: "Reason" },
        { key: "source", label: "Source" },
        { key: "added_at", label: "Added", render: (r) => fmtTime(r.added_at) },
        { key: "status", label: "Status", render: (r) => badge(r.status, "info") },
        { key: "x", label: "Action", render: (r) => h("button", { type: "button", class: "disc-mini-btn", onclick: async () => {
          if (!await window.nexusConfirm("Untrack instrument", `Stop tracking ${r.symbol}?`)) return;
          try { await postJson(`tracking/${encodeURIComponent(r.symbol)}`); await loadTracked(true); renderLensPanel(); }
          catch (err) { S.notice = err.message; renderTrackForm(); }
        } }, `Untrack ${r.symbol}`) },
      ], rows, { empty: "Nothing tracked yet. Use Track on a ranked row and give a reason." }));
    } else if (S.lens === "sectors") {
      const data = await cachedJson("scanner/sector-summary", { ttl: 30000 });
      S.sectors = data.rows || [];
      paintSectorOptions();
      node = panel(`Sectors (${data.source || "UNAVAILABLE"})`, table([
        { key: "sector", label: "Sector", render: (s) => h("button", { type: "button", class: "disc-sym-btn", onclick: () => { S.sector = s.sector; S.lens = "ranked"; paintChips(); syncControls(); renderUnifiedBody(); } }, s.sector) },
        { key: "instrument_count", label: "Instruments", num: true },
        { key: "advancing", label: "Adv", num: true },
        { key: "declining", label: "Dec", num: true },
        { key: "avg_change_pct", label: "Avg change", num: true, render: (s) => h("span", { class: tone(s.avg_change_pct) === "pos" ? "disc-pos" : tone(s.avg_change_pct) === "neg" ? "disc-neg" : "" }, fmtPct(s.avg_change_pct)) },
        { key: "top_gainer", label: "Top gainer", render: (s) => (s.top_gainer ? `${s.top_gainer.symbol} ${fmtPct(s.top_gainer.change_pct)}` : "—") },
      ], S.sectors, { empty: (data.data_warnings || [])[0] || "No sector data yet." }));
    } else if (S.lens === "ipos") {
      const data = await cachedJson("investment/ipos?status=upcoming", { ttl: 60000 });
      node = panel("IPOs (upcoming)", table([
        { key: "company_name", label: "Company" },
        { key: "issue_type", label: "Type" },
        { key: "bidding_start_date", label: "Opens" },
        { key: "bidding_end_date", label: "Closes" },
        { key: "maximum_price", label: "Max price", num: true, render: (i) => fmtNum(i.maximum_price) },
      ], data.rows || [], { empty: "No upcoming IPOs reported." }));
    } else if (S.lens === "events") {
      const data = await cachedJson("intelligence/events?sort=score", { ttl: 30000 });
      node = panel("Corporate events", table([
        { key: "symbol", label: "Symbol", render: (e) => h("button", { type: "button", class: "disc-sym-btn", onclick: () => { selectSymbol(e.symbol); location.hash = "#ai-research"; } }, e.symbol) },
        { key: "category", label: "Category" },
        { key: "title", label: "Event" },
        { key: "materiality", label: "Materiality", num: true },
        { key: "published_at", label: "Published", render: (e) => fmtTime(e.published_at) },
      ], (data || []).slice(0, 50), { empty: "No verified corporate events recorded." }));
    } else if (S.lens === "news") {
      node = await radarNews({
        tracked: S.tracked,
        onSymbol: (sym) => { selectSymbol(sym); location.hash = "#ai-research"; },
        track: async (sym, story) => {
          try { await postJson("tracking", { symbol: sym, reason: trackReason(story) }); S.notice = null; await loadTracked(true); }
          catch (err) { S.notice = err.message; }
          renderTrackForm(); renderLensPanel();
        },
      });
    } else if (S.lens === "breakouts") {
      node = panel("Breakouts", stateMsg("unavailable", "No breakout scanner endpoint exists in the backend yet, so nothing is shown rather than guessing. Momentum and Volume cover the nearest signals."));
    }
    if (node && S.lens === activeLens) shell.altBody.replaceChildren(node);
  } catch (err) {
    if (S.lens === activeLens) shell.altBody.replaceChildren(panel("Discover", stateMsg("unavailable", `View unavailable: ${err.message}`)));
  } finally {
    if (S.lens === activeLens) shell.busy.hidden = true;
  }
}

// ---- Start Research Drawer (reuses /api/research/sessions verbatim) ----
function updateStartResearchLabel() {
  if (!shell?.startResearchBtn) return;
  const n = S.selectedSymbols.size;
  shell.startResearchBtn.textContent = n ? `Start Research (${n})` : "Start Research";
}

function buildResearchDrawer() {
  if (researchDrawer) return researchDrawer;
  const f = {};
  const field = (lbl, el) => h("label", { class: "drd-field" }, lbl, el);
  f.mode = h("select", { id: "dr-mode" },
    [["auto", "Automatic"], ["individual", "Selected stocks (individual)"], ["live", "Live market research"],
      ["after_market", "After-market research"], ["weekend_holiday", "Weekend / holiday research"],
      ["pre_market", "Pre-market preparation"], ["long_term", "Long-term investment research"],
      ["historical_screen", "Full-market historical screening"]].map(([v, l]) => h("option", { value: v }, l)));
  f.symbols = h("input", { id: "dr-symbols", type: "text", maxlength: 500, placeholder: "Blank = full catalog (e.g. INFY, BSE:INFY)" });
  f.minutes = h("input", { id: "dr-minutes", type: "number", min: 5, max: 720, value: 120, required: true });
  f.profile = h("select", { id: "dr-profile" },
    [["live", "Live"], ["balanced", "Balanced"], ["deep", "Deep research"]].map(([v, l]) => h("option", { value: v, selected: v === "balanced" ? "" : null }, l)));
  f.ai_calls = h("input", { id: "dr-calls", type: "number", min: 0, max: 500, value: 30, required: true });
  f.shortlist = h("input", { id: "dr-shortlist", type: "number", min: 1, max: 50, value: 15, required: true });
  f.ai_paid_usd = h("input", { id: "dr-budget", type: "number", min: 0, max: 50, step: ".0001", value: 0, required: true });
  f.ai_daily_usd = h("input", { id: "dr-daily", type: "number", min: 0, max: 100, step: ".0001", value: 0, required: true });
  f.ai_monthly_usd = h("input", { id: "dr-monthly", type: "number", min: 0, max: 500, step: ".0001", value: 0, required: true });
  f.msg = h("p", { id: "dr-msg", class: "drd-msg", role: "status", "aria-live": "polite" });
  f.activeBox = h("div", { class: "drd-active", id: "dr-active" });
  f.submit = h("button", { type: "submit", class: "ws-btn primary", id: "dr-submit" }, "Launch research");

  const setPreset = (mode, syms) => { f.mode.value = mode; f.symbols.value = syms; f.msg.textContent = ""; };
  const presets = h("div", { class: "drd-presets" },
    h("button", { type: "button", class: "disc-chip", onclick: () => setPreset("individual", [...S.selectedSymbols].join(", ") || NexusStore.get("symbol") || "") }, "Selected stocks"),
    h("button", { type: "button", class: "disc-chip", onclick: () => setPreset("auto", [...S.selectedSymbols].join(", ")) }, "Batch research"),
    h("button", { type: "button", class: "disc-chip", onclick: () => setPreset("historical_screen", "") }, "Historical screen"),
    h("button", { type: "button", class: "disc-chip", onclick: () => setPreset("auto", "") }, "Full catalog"));

  const form = h("form", {
    class: "drd-shell",
    onsubmit: async (e) => {
      e.preventDefault();
      f.submit.disabled = true;
      f.msg.className = "drd-msg";
      f.msg.textContent = "Submitting research request…";
      const payload = {
        mode: f.mode.value,
        minutes: f.minutes.valueAsNumber,
        performance_profile: f.profile.value,
        symbols: f.symbols.value.split(",").map((s) => s.trim()).filter(Boolean),
        ai_calls: f.ai_calls.valueAsNumber,
        shortlist: f.shortlist.valueAsNumber,
        ai_paid_usd: f.ai_paid_usd.valueAsNumber,
        ai_daily_usd: f.ai_daily_usd.valueAsNumber,
        ai_monthly_usd: f.ai_monthly_usd.valueAsNumber,
      };
      try {
        const res = await postJson("research/sessions", payload);
        f.msg.textContent = `Research started (${String(res.research_id).slice(0, 8)}). Progress stays visible without blocking Discover.`;
        await refreshResearchStatus();
      } catch (err) {
        f.msg.className = "drd-msg bad";
        f.msg.textContent = err.message;
      } finally {
        f.submit.disabled = false;
      }
    },
  },
    h("header", {},
      h("h2", { id: "drd-title" }, "Start research ", badge("RESEARCH ONLY", "info")),
      h("button", { type: "button", class: "ws-btn", "aria-label": "Close research drawer", onclick: () => researchDrawer.close() }, "Close")),
    h("div", { class: "drd-body" },
      presets,
      h("div", { class: "drd-grid" },
        field("Mode", f.mode),
        field("Performance profile", f.profile),
        field("Duration (minutes)", f.minutes),
        field("Shortlist size", f.shortlist)),
      field("Symbols (comma separated; blank = full catalog)", f.symbols),
      h("details", { class: "drd-advanced" },
        h("summary", {}, "AI request & budget limits"),
        h("div", { class: "drd-grid" },
          field("AI request limit", f.ai_calls),
          field("Research budget (USD)", f.ai_paid_usd),
          field("Account daily cap (USD)", f.ai_daily_usd),
          field("Account monthly cap (USD)", f.ai_monthly_usd))),
      f.activeBox,
      h("p", { class: "disc-note" }, "Research runs in the background without freezing Discover. Five-specialist consensus and Risk Guardian remain mandatory before any paper entry."),
      f.msg),
    h("footer", { class: "drd-foot" },
      h("button", { type: "button", class: "ws-btn", onclick: () => researchDrawer.close() }, "Close"),
      f.submit));

  rFields = f;
  researchDrawer = h("dialog", { id: "disc-research-drawer", class: "disc-research-drawer", "aria-labelledby": "drd-title" }, form);
  researchDrawer.addEventListener("close", () => shell?.startResearchBtn?.focus({ preventScroll: true }));
  document.body.append(researchDrawer);
  return researchDrawer;
}

async function refreshResearchStatus() {
  try {
    const view = await cachedJson("research/sessions", { ttl: 0, force: true });
    S.researchRun = view.run || null;
    S.activeJobs = view.active_jobs || [];
    if (shell) renderCoverage();
    if (!rFields) return;
    const run = S.researchRun;
    if (!run) {
      rFields.activeBox.replaceChildren(h("span", { class: "disc-muted" }, "No active research session."));
      return;
    }
    const actionBtn = (act, label, dis) => h("button", {
      type: "button",
      class: "disc-mini-btn",
      disabled: dis,
      onclick: async () => {
        try {
          await postJson(`research/sessions/${encodeURIComponent(run.id)}/${act}`, {});
          rFields.msg.textContent = `Research ${act} applied.`;
          await refreshResearchStatus();
        } catch (err) {
          rFields.msg.className = "drd-msg bad";
          rFields.msg.textContent = err.message;
        }
      },
    }, label);
    rFields.activeBox.replaceChildren(
      h("div", { class: "drd-active-row" },
        badge(String(run.state || "IDLE").replaceAll("_", " "), run.state === "RUNNING" ? "info" : ""),
        h("strong", {}, `${String(run.id || "").slice(0, 8)}`),
        h("span", { class: "disc-muted" }, `Scanned ${view.counts?.scanned ?? 0} / ${view.counts?.eligible ?? 0}`)),
      h("div", { class: "drd-active-row" },
        actionBtn("pause", "Pause", !["RUNNING", "QUEUED"].includes(run.state)),
        actionBtn("resume", "Resume", run.state !== "PAUSED"),
        actionBtn("stop", "Stop", !["RUNNING", "QUEUED", "PAUSED"].includes(run.state))),
    );
  } catch { /* keep drawer responsive */ }
}

function openResearchDrawer() {
  const dlg = buildResearchDrawer();
  if (S.selectedSymbols.size) {
    rFields.symbols.value = [...S.selectedSymbols].join(", ");
    rFields.mode.value = "individual";
  }
  rFields.msg.className = "drd-msg";
  rFields.msg.textContent = "";
  if (!dlg.open) dlg.showModal();
  refreshResearchStatus();
}

// ---- Toolbar & controls ----
function paintChips() {
  shell.chips.replaceChildren(
    ...LENSES.map(([id, label]) => h("button", {
      type: "button",
      class: "disc-chip",
      dataset: { testid: `lens-${id}` },
      "aria-pressed": String(S.lens === id),
      onclick: () => {
        S.lens = id;
        S.page = 0;
        history.replaceState(null, "", `#discover/${id}`);
        paintChips();
        if (id === "watchlist") {
          loadWatchlistsLazy();
          renderUnifiedBody();
        } else if (BOARD_VIEW[id]) renderUnifiedBody();
        else renderLensPanel();
      },
    }, label)),
    h("button", {
      type: "button",
      class: "disc-chip overlay",
      dataset: { testid: "chip-order-flow" },
      "aria-pressed": String(S.showFlow),
      onclick: async () => {
        S.showFlow = !S.showFlow;
        paintChips();
        if (S.showFlow) await loadFlowOverlay();
        if (BOARD_VIEW[S.lens] || S.lens === "watchlist") renderUnifiedTable();
      },
    }, "Order Flow"),
    h("button", {
      type: "button",
      class: "disc-chip overlay",
      dataset: { testid: "chip-order-blocks" },
      "aria-pressed": String(S.showBlocks),
      onclick: async () => {
        S.showBlocks = !S.showBlocks;
        paintChips();
        if (S.showBlocks) await loadBlocksOverlay();
        if (BOARD_VIEW[S.lens] || S.lens === "watchlist") renderUnifiedTable();
      },
    }, "Order Blocks"),
  );
}

function paintSectorOptions() {
  if (!shell?.sectorSel) return;
  const set = new Set(S.sectors.map((s) => s.sector).filter(Boolean));
  for (const r of S.rows) if (r.sector) set.add(r.sector);
  const current = S.sector;
  shell.sectorSel.replaceChildren(
    h("option", { value: "" }, "All sectors"),
    ...[...set].sort().map((sec) => h("option", { value: sec, selected: sec === current ? "" : null }, sec)),
  );
}

function paintWatchlistOptions() {
  if (!shell?.wlSel) return;
  shell.wlSel.replaceChildren(
    h("option", { value: "" }, "Tracked symbols"),
    ...S.watchlists.map((w) => h("option", { value: w.id, selected: w.id === S.watchlistId ? "" : null }, `${w.name} (${w.members ?? 0})`)),
  );
}

function syncControls() {
  if (!shell) return;
  shell.exBadge.textContent = `Exchange: ${NexusStore.getExchange()}`;
  shell.horizonSel.value = S.horizon;
  shell.dirSel.value = S.direction;
  shell.freshSel.value = S.freshness;
  shell.liqSel.value = S.liquidity;
  shell.outSel.value = S.outcome;
  if (shell.sectorSel) shell.sectorSel.value = S.sector;
}

function build(root) {
  shell = {
    coverage: h("div", { class: "disc-cov-panel" }),
    chips: h("div", { class: "disc-chips", role: "group", "aria-label": "Discovery filters" }),
    form: h("div"),
    overlayNote: h("div"),
    tableWrap: h("div", { class: "disc-table-wrap" }),
    pager: h("div", { class: "disc-pager" }),
    busy: badge("Updating…", "info"),
    exBadge: h("span", { class: "disc-ex-pill", id: "disc-exchange-badge" }),
    startResearchBtn: h("button", {
      type: "button",
      id: "disc-start-research",
      class: "ws-btn primary",
      dataset: { testid: "discover-start-research" },
      onclick: openResearchDrawer,
    }, "Start Research"),
    altBody: h("div", { class: "disc-alt-body", hidden: true }),
  };
  shell.busy.hidden = true;

  shell.search = h("input", {
    id: "disc-search",
    type: "search",
    placeholder: "Search symbol, company, sector, reason",
    "aria-label": "Filter opportunities",
    value: S.q,
    oninput: (e) => {
      S.q = e.target.value;
      clearTimeout(searchTimer);
      if (BOARD_VIEW[S.lens] || S.lens === "watchlist") renderUnifiedTable();
      searchTimer = setTimeout(() => {
        S.page = 0;
        if (BOARD_VIEW[S.lens] || S.lens === "watchlist") loadBoard();
      }, 300);
    },
  });
  shell.horizonSel = h("select", {
    id: "disc-horizon",
    "aria-label": "Time horizon",
    title: "Opportunity board API currently filters All horizons and Long-term only",
    onchange: (e) => { S.horizon = e.target.value; S.page = 0; if (BOARD_VIEW[S.lens] || S.lens === "watchlist") loadBoard(); },
  }, [["all", "All horizons"], ["long_term", "Long-term"], ["intraday", "Intraday (board: all)"], ["swing", "Swing (board: all)"], ["short_term", "Short-term (board: all)"], ["multibagger", "Multibagger (board: all)"]].map(([v, l]) => h("option", { value: v }, l)));
  shell.dirSel = h("select", {
    id: "disc-direction",
    "aria-label": "Direction",
    onchange: (e) => { S.direction = e.target.value; if (BOARD_VIEW[S.lens] || S.lens === "watchlist") renderUnifiedTable(); },
  }, [["all", "All directions"], ["bullish", "Bullish"], ["bearish", "Bearish"]].map(([v, l]) => h("option", { value: v }, l)));
  shell.freshSel = h("select", {
    id: "disc-freshness",
    "aria-label": "Data freshness",
    onchange: (e) => { S.freshness = e.target.value; if (BOARD_VIEW[S.lens] || S.lens === "watchlist") renderUnifiedTable(); },
  }, [["all", "All freshness"], ["fresh", "Fresh / Live"], ["historical", "Historical / Cached"], ["stale", "Stale / Unavailable"]].map(([v, l]) => h("option", { value: v }, l)));

  shell.sectorSel = h("select", {
    id: "disc-sector",
    onchange: (e) => { S.sector = e.target.value; S.page = 0; if (BOARD_VIEW[S.lens] || S.lens === "watchlist") loadBoard(); },
  }, h("option", { value: "" }, "All sectors"));
  shell.liqSel = h("select", {
    id: "disc-liquidity",
    onchange: (e) => { S.liquidity = e.target.value; if (BOARD_VIEW[S.lens] || S.lens === "watchlist") renderUnifiedTable(); },
  }, [["all", "All liquidity"], ["qualified", "Qualified / Liquid"], ["turnover_1cr", "Turnover ≥ ₹1Cr"], ["rvol_1_5", "Rel vol ≥ 1.5×"]].map(([v, l]) => h("option", { value: v }, l)));
  shell.wlSel = h("select", {
    id: "disc-watchlist",
    onchange: async (e) => {
      S.watchlistId = e.target.value;
      await loadWatchlistMembers(S.watchlistId);
      if (S.lens === "watchlist") renderUnifiedTable();
    },
  }, h("option", { value: "" }, "Tracked symbols"));
  shell.outSel = h("select", {
    id: "disc-outcome",
    onchange: (e) => { S.outcome = e.target.value; if (BOARD_VIEW[S.lens] || S.lens === "watchlist") renderUnifiedTable(); },
  }, [["all", "All outcomes"], ["APPROVED", "Approved"], ["WATCHLIST", "Watchlist"], ["REJECTED", "Rejected"], ["INSUFFICIENT_DATA", "Insufficient Data"]].map(([v, l]) => h("option", { value: v }, l)));
  shell.ofModeSel = h("select", {
    id: "disc-of-mode",
    onchange: async (e) => { S.ofMode = e.target.value; if (S.showFlow) { await loadFlowOverlay(true); renderUnifiedTable(); } },
  }, [["best_setup", "Best Complete Setup"], ["strongest_flow", "Strongest Order Flow"], ["momentum_flow", "Momentum + Flow"]].map(([v, l]) => h("option", { value: v }, l)));
  shell.ofIvSel = h("select", {
    id: "disc-of-interval",
    onchange: async (e) => {
      S.ofInterval = e.target.value;
      const jobs = [];
      if (S.showFlow) jobs.push(loadFlowOverlay(true));
      if (S.showBlocks) jobs.push(loadBlocksOverlay(true));
      await Promise.all(jobs);
      if (BOARD_VIEW[S.lens] || S.lens === "watchlist") renderUnifiedTable();
    },
  }, ["5m", "15m", "1h", "1d"].map((iv) => h("option", { value: iv }, iv)));

  const advanced = h("details", {
    id: "disc-advanced",
    class: "disc-advanced",
    ontoggle: (e) => {
      if (e.target.open) { loadSectorsLazy(); loadWatchlistsLazy(); }
    },
  },
    h("summary", {}, "More filters"),
    h("div", { class: "disc-advanced-grid" },
      h("label", { class: "disc-field" }, "Sector", shell.sectorSel),
      h("label", { class: "disc-field" }, "Liquidity", shell.liqSel),
      h("label", { class: "disc-field" }, "Watchlist", shell.wlSel),
      h("label", { class: "disc-field" }, "Outcome", shell.outSel),
      h("label", { class: "disc-field" }, "Flow mode", shell.ofModeSel),
      h("label", { class: "disc-field" }, "Flow timeframe", shell.ofIvSel)));

  const toolbar = h("div", { class: "disc-toolbar-card" },
    shell.chips,
    h("div", { class: "disc-controls" }, shell.search, shell.horizonSel, shell.dirSel, shell.freshSel, shell.exBadge),
    advanced);

  shell.unifiedCard = panel("Ranked opportunities", [
    shell.overlayNote,
    h("p", { class: "disc-note" }, "Preliminary rankings are not approved trade signals. Only unanimous 5-specialist consensus plus independent Risk Guardian approval yields APPROVED."),
    shell.tableWrap,
    shell.pager,
  ]);

  root.replaceChildren(
    h("div", { class: "disc-intro" },
      h("p", {}, "Unified NSE/BSE opportunity discovery across ranked screening, momentum, volume, watchlists, sectors, IPOs, events, and optional F&O Order Flow / Order Block overlays."),
      h("div", { class: "disc-head-acts" }, shell.busy, shell.startResearchBtn)),
    shell.coverage,
    toolbar,
    shell.form,
    shell.unifiedCard,
    shell.altBody,
  );
  paintChips();
  syncControls();
  renderUnifiedTable();
}

async function initialRefresh(force = false) {
  lastRefreshAt = Date.now();
  // Coalesced single wave: reuse opportunities coverage rather than duplicate limit=1 requests
  const [disc] = await Promise.all([
    cachedJson("discovery", { force }).catch(() => null),
    loadTracked(force),
    (BOARD_VIEW[S.lens] || S.lens === "watchlist") ? loadBoard({ force }) : renderLensPanel(),
  ]);
  if (disc) S.discCov = disc;
  renderCoverage();
}

function applyRouteSub() {
  const raw = subview("ranked");
  const base = location.hash.replace(/^#/, "").split("?")[0].split("/")[0];
  if (raw === "order-flow") { S.showFlow = true; S.lens = "ranked"; return; }
  if (raw === "order-blocks") { S.showBlocks = true; S.lens = "ranked"; return; }
  if (raw === "long-term") {
    S.horizon = "long_term";
    S.lens = "ranked";
    if (base === "discover" || base === "radar") history.replaceState(null, "", `#${base}/ranked`);
    return;
  }
  if (raw === "watchlists") { S.lens = "watchlist"; loadWatchlistsLazy(); return; }
  const mapped = LENSES.some(([id]) => id === raw) ? raw : SUBVIEW_ALIASES[raw] || "ranked";
  S.lens = mapped;
  if (mapped !== raw && (base === "discover" || base === "radar")) {
    history.replaceState(null, "", `#${base}/${mapped}`);
  }
}

onView("discover", async (root) => {
  if (!shell || !root.contains(shell.coverage)) build(root);
  // the shell fires nexus:view, hashchange microtask, and setPage tickPollers for one navigation: refresh once
  const key = `${NexusStore.getExchange()}|${location.hash}`;
  if (key === lastView.key && Date.now() - lastView.at < 600) return;
  lastView = { key, at: Date.now() };
  applyRouteSub();
  paintChips();
  syncControls();
  await initialRefresh(false);
});

NexusStore.subscribe("exchange", () => {
  cache.clear();
  if (!shell) return;
  syncControls();
  if (document.documentElement.dataset.nexusWorkspace === "discover") {
    // shell.js also fires hashchange after exchange changes; record lastView so onView does not double-fetch
    lastView = { key: `${NexusStore.getExchange()}|${location.hash}`, at: Date.now() };
    S.page = 0;
    initialRefresh(true);
  }
});

// Single 20s poll while visible; skips while typing inside Discover inputs or right after a view refresh
poll("discover", () => {
  if (!shell || document.activeElement?.closest?.("#ws-discover input, #ws-discover select")) return;
  if (Date.now() - lastRefreshAt < 2000) return;
  if (BOARD_VIEW[S.lens] || S.lens === "watchlist") initialRefresh(true);
}, POLL_MS, ["discover", "radar"]);
