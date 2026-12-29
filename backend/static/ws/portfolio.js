import { h, panel, table, metric, badge, stateMsg, tabs, subview, onView, poll, safeRead, selectSymbol, fmtNum, fmtPct, fmtMoney, fmtTime, updatedTag, tone } from "/assets/ws/ui.js";
import { mountGatePanel } from "/assets/ws/gate-panel.js";
import { loadRisks, riskBadge, riskList } from "/assets/ws/news-ui.js";
import { openPaperOrderTicket } from "/assets/ws/paper-ticket.js";

// Unified PORTFOLIO workspace (#portfolio; absorbs #guardian/* and #lab/* compatibility routes).
// 4 sections (1 tab strip, 0 nested tabs), max 6 KPI tiles, 1 visible segmented table,
// and triggers the SINGLE shared Paper Order Ticket drawer (ws/paper-ticket.js).

const SECTIONS = [
  ["overview", "Overview"],
  ["positions", "Positions & Orders"],
  ["trading", "Paper Trading"],
  ["performance", "Performance"],
];
const SEC_ALIAS = { paper: "overview", real: "overview", risk: "overview", rotation: "positions", outcomes: "performance", backtest: "performance", stress: "performance", sessions: "performance" };
const RANGES = [["1D", 1], ["7D", 7], ["30D", 30], ["1Y", 365], ["Inception", 3650]];
const ROT_STATE = { EXIT_RESERVED: "Awaiting approval to sell", PROCEEDS_RESERVED: "Sale confirmed, validating replacement", COMPLETED: "Completed", CANCELLED: "Cancelled" };

const paise = (v) => (v == null ? null : v / 100);
const pnlOf = (p) => (p.mark == null ? null : p.quantity * (p.mark - p.average_price));
const sig = (v) => h("span", { class: tone(v) === "pos" ? "pf-pos" : tone(v) === "neg" ? "pf-neg" : "" }, v == null ? "—" : fmtMoney(v));
const ist = (offsetDays = 0) => new Date(Date.now() - offsetDays * 864e5).toLocaleDateString("sv-SE", { timeZone: "Asia/Kolkata" });

let root = null;
let seg = "positions"; // Positions | Pending | Fills | Rejected
let range = "30D";
let selectedSym = null;
let newsRisks = { error: "not loaded" };
let cache = { paper: null, dash: null, eng: null };
let rotId = null;

function activeSection() {
  const raw = subview("overview");
  return SECTIONS.some(([id]) => id === raw) ? raw : (SEC_ALIAS[raw] || "overview");
}

function statusBar(d) {
  const ds = d?.data_status || {};
  const rec = d?.reconciliation || {};
  const modeKind = ds.data_mode === "LIVE MARKET DATA" ? "pos" : ds.data_mode === "SIMULATED" ? "info" : "warn";
  return h("div", { class: "pf-status-bar", dataset: { testid: "guardian-data-status" } },
    badge(ds.data_mode || "HISTORICAL DATA", modeKind),
    badge("PAPER POSITION", "info"),
    badge("SIMULATED FILL", "info"),
    badge(rec.unresolved ? `RECONCILE BLOCKED (${rec.unresolved})` : "RECONCILE OK", rec.unresolved ? "neg" : "pos"),
    h("span", { class: "pf-note" }, `Connection: ${ds.connection || "—"} · Auth: ${ds.token_status || "—"} · Last quote: ${ds.last_quote_at ? fmtTime(ds.last_quote_at) : "None"}`),
    updatedTag(Date.now(), { label: "Refreshed", testid: "portfolio-last-updated" }),
    h("button", { type: "button", class: "pf-btn primary", style: "margin-left:auto", dataset: { testid: "open-paper-ticket" }, onclick: () => openPaperOrderTicket({ side: "BUY" }) }, "Open Paper Order Ticket"));
}

// ---- Section 1: Overview (max 6 KPI tiles + collapsed Broker snapshot) ----
async function renderOverview(body, force = false) {
  const opt = force ? { refresh: true } : undefined;
  const [pRes, dRes, eRes] = await Promise.all([safeRead("guardian/positions", opt), safeRead("dashboard", opt), safeRead("engine", opt)]);
  if (pRes.error) { body.replaceChildren(stateMsg("unavailable", `Portfolio unavailable: ${pRes.error}`)); return; }
  const d = pRes.data;
  const dash = dRes.data || {};
  cache.paper = d;
  cache.dash = dash;
  cache.eng = eRes.data || {};
  const rows = d.positions || [];
  const withMark = rows.filter((p) => p.mark != null);
  const cost = withMark.reduce((s, p) => s + p.quantity * p.average_price, 0);
  const realized = d.realized_net_paise != null ? paise(d.realized_net_paise) : null;
  const unreal = d.unrealized_paise != null ? paise(d.unrealized_paise) : (withMark.length ? withMark.reduce((s, p) => s + pnlOf(p), 0) : null);
  const retPct = dash.starting_capital && d.equity != null ? ((d.equity / dash.starting_capital) - 1) * 100 : (withMark.length && cost ? (100 * (unreal ?? 0)) / cost : null);
  const ts = d.trade_stats || {};

  // Sector concentration bars
  const weights = {};
  for (const p of withMark) { const s = p.sector || "Unclassified"; weights[s] = (weights[s] || 0) + p.quantity * p.mark; }
  const totalW = Object.values(weights).reduce((a, b) => a + b, 0);
  const sectorEl = !totalW
    ? stateMsg("empty", rows.length ? "No marked positions to weigh." : "No open paper positions.")
    : h("div", {}, Object.entries(weights).sort((a, b) => b[1] - a[1]).map(([s, v]) => h("div", { class: "pf-bar" },
      h("span", {}, s), h("div", { class: "pf-track" }, h("i", { style: `width:${((100 * v) / totalW).toFixed(1)}%` })), h("strong", {}, `${((100 * v) / totalW).toFixed(1)}%`))));

  const exposed = withMark.reduce((s, p) => s + p.quantity * p.mark, 0);
  const riskEl = h("dl", { class: "pf-dl" },
    h("dt", {}, "Per-trade buy cap"), h("dd", {}, dash.buy_cap != null ? fmtMoney(dash.buy_cap) : "—"),
    h("dt", {}, "Starting capital"), h("dd", {}, dash.starting_capital != null ? fmtMoney(dash.starting_capital) : "—"),
    h("dt", {}, "Reserved cash"), h("dd", {}, fmtMoney(paise(dash.reserved_cash_paise))),
    h("dt", {}, "Gross exposure"), h("dd", {}, fmtMoney(exposed)),
    h("dt", {}, "Positions with stop"), h("dd", {}, `${(cache.eng.managed_positions || []).length} of ${rows.length}`),
    h("dt", {}, "Emergency stop"), h("dd", { class: dash.emergency_stop ? "pf-neg" : "" }, dash.emergency_stop ? "ACTIVE" : "off"));

  const brokerBody = h("div", { class: "pf-details-body" }, stateMsg("loading", "Expand to load read-only broker snapshot…"));
  const brokerDetails = h("details", {
    id: "pf-broker-details",
    class: "pf-details",
    ontoggle: async (e) => {
      if (!e.target.open) return;
      const r = await safeRead("holdings");
      if (r.error) { brokerBody.replaceChildren(stateMsg("unavailable", `Holdings unavailable: ${r.error}`)); return; }
      const { recorded, broker } = r.data || {};
      brokerBody.replaceChildren(
        h("p", { class: "pf-note" }, badge("REAL · READ-ONLY", "warn"), " Separate from your paper account. Broker status: ", h("strong", {}, broker?.status || "DISCONNECTED")),
        table([
          { key: "symbol", label: "Symbol" },
          { key: "quantity", label: "Qty", num: true },
          { key: "a", label: "Avg", num: true, render: (x) => fmtMoney(paise(x.average_paise)) },
          { key: "m", label: "Mark", num: true, render: (x) => (x.mark_paise == null ? "—" : fmtMoney(paise(x.mark_paise))) },
          { key: "u", label: "Unrealised", num: true, render: (x) => sig(paise(x.unrealized_paise)) },
        ], recorded?.rows || [], { empty: "No recorded real holdings." }));
    },
  }, h("summary", {}, "Broker Snapshot · Real Holdings (Read-Only, Separate from Paper)"), brokerBody);

  body.replaceChildren(
    statusBar(d),
    h("div", { class: "ws-metrics pf-metrics" },
      metric("Total portfolio value", fmtMoney(d.equity)),
      metric("Invested amount", fmtMoney(paise(d.invested_paise ?? Math.round(cost * 100)))),
      metric("Available cash", fmtMoney(paise(d.available_cash_paise ?? (d.cash != null ? d.cash * 100 : null)))),
      metric("Realized P&L", realized == null ? "—" : fmtMoney(realized), tone(realized) === "pos" ? "pf-pos" : tone(realized) === "neg" ? "pf-neg" : ""),
      metric("Unrealized P&L", unreal == null ? "—" : fmtMoney(unreal), tone(unreal) === "pos" ? "pf-pos" : tone(unreal) === "neg" ? "pf-neg" : ""),
      metric("Overall return", retPct == null ? "—" : fmtPct(retPct), tone(retPct) === "pos" ? "pf-pos" : tone(retPct) === "neg" ? "pf-neg" : "")),
    h("div", { class: "pf-stats-bar" },
      h("span", {}, "Open positions", h("strong", {}, String(rows.length))),
      h("span", {}, "Closed today", h("strong", {}, String(ts.closed_today ?? 0))),
      h("span", {}, "Win rate today", h("strong", {}, ts.win_rate_pct != null ? `${ts.win_rate_pct}%` : "—")),
      h("span", {}, "Total fees", h("strong", {}, fmtMoney(paise(d.total_fees_paise)))),
      h("span", {}, "Gross exposure", h("strong", {}, ts.exposure_pct != null ? `${ts.exposure_pct}%` : "—")),
      h("span", {}, "Capital utilization", h("strong", {}, ts.capital_utilization_pct != null ? `${ts.capital_utilization_pct}%` : "—"))),
    h("div", { class: "ws-grid" },
      panel("Concentration by sector", sectorEl),
      panel("Risk limits & exposure", riskEl)),
    brokerDetails);
  if (subview("") === "real") brokerDetails.open = true;
}

// ---- Section 2: Positions & Orders (1 segmented table + collapsed Rotation) ----
async function renderPositions(body, force = false) {
  const [pRes, nr] = await Promise.all([safeRead("guardian/positions", force ? { refresh: true } : undefined), loadRisks()]);
  newsRisks = nr;
  if (pRes.error) { body.replaceChildren(stateMsg("unavailable", `Positions unavailable: ${pRes.error}`)); return; }
  const d = pRes.data;
  cache.paper = d;
  const tableHost = h("div", { class: "pf-table-wrap" });
  const detailHost = h("div", {});

  const pick = (sym) => {
    selectedSym = sym;
    const p = (d.positions || []).find((x) => x.symbol === sym);
    const gateHost = h("div", {});
    detailHost.replaceChildren(panel(`${sym} · Position detail & gate`, h("div", {},
      p ? h("p", { class: "pf-note" }, `Opened ${fmtTime(p.opened_at)}. ${p.thesis || "No thesis stored."}`) : null,
      h("div", { style: "display:flex;gap:8px;margin-bottom:8px;flex-wrap:wrap" },
        h("button", { type: "button", class: "pf-mini", onclick: () => { selectSymbol(sym); location.hash = "#ai-research"; } }, "Open in AI Research"),
        p ? h("button", { type: "button", class: "pf-mini", onclick: () => openPaperOrderTicket({ symbol: sym, side: "SELL", qty: p.quantity }) }, "Sell in Paper Ticket") : null),
      h("h4", { style: "margin:8px 0 4px;font-size:12px" }, "News risk"),
      riskList(newsRisks, sym),
      gateHost)));
    mountGatePanel(gateHost, sym).catch(() => {});
  };

  const paintSegTable = () => {
    if (seg === "positions") {
      tableHost.replaceChildren(table([
        { key: "symbol", label: "Symbol", render: (p) => h("button", { type: "button", class: "pf-sym", onclick: () => pick(p.symbol) }, p.symbol) },
        { key: "quantity", label: "Qty", num: true },
        { key: "average_price", label: "Avg ₹", num: true, render: (p) => fmtNum(p.average_price) },
        { key: "mark", label: "Current ₹", num: true, render: (p) => (p.mark == null ? "stale" : fmtNum(p.mark)) },
        { key: "invested", label: "Invested", num: true, render: (p) => fmtMoney(p.quantity * p.average_price) },
        { key: "mkt", label: "Market Val", num: true, render: (p) => (p.mark == null ? "—" : fmtMoney(p.quantity * p.mark)) },
        { key: "pnl", label: "Unrealised", num: true, render: (p) => sig(pnlOf(p)) },
        { key: "prot", label: "Stop / Target", render: (p) => (p.stop == null ? "none" : `${fmtNum(p.stop)} / ${fmtNum(p.target)}`) },
        { key: "news", label: "News", render: (p) => riskBadge(newsRisks, p.symbol) },
        { key: "act", label: "Action", render: (p) => h("button", { type: "button", class: "pf-mini", onclick: () => openPaperOrderTicket({ symbol: p.symbol, side: "SELL", qty: p.quantity }) }, "Sell") },
      ], d.positions || [], { empty: "No open paper positions." }));
    } else if (seg === "pending") {
      tableHost.replaceChildren(table([
        { key: "symbol", label: "Symbol" }, { key: "side", label: "Side" }, { key: "order_type", label: "Type" },
        { key: "qty", label: "Fill / Qty", render: (o) => `${o.filled_quantity}/${o.quantity}` },
        { key: "px", label: "Limit / Trigger", render: (o) => (o.limit_price_paise ? fmtMoney(paise(o.limit_price_paise)) : o.trigger_price_paise ? fmtMoney(paise(o.trigger_price_paise)) : "MKT") },
        { key: "state", label: "State", render: (o) => badge(o.state, o.state === "PARTIALLY_FILLED" ? "warn" : "info") },
        { key: "act", label: "", render: (o) => h("button", { type: "button", class: "pf-mini", onclick: async () => {
          await fetch(`/api/paper-orders/${encodeURIComponent(o.id)}/cancel`, { method: "POST", cache: "no-store" });
          render(root);
        } }, "Cancel") },
      ], d.pending_orders || [], { empty: "No pending paper orders." }));
    } else if (seg === "fills") {
      tableHost.replaceChildren(table([
        { key: "symbol", label: "Symbol" }, { key: "side", label: "Side" }, { key: "quantity", label: "Qty", num: true },
        { key: "price", label: "Fill ₹", num: true, render: (t) => fmtNum(t.price) },
        { key: "fee", label: "Fees", num: true, render: (t) => fmtMoney(paise(t.fee_paise)) },
        { key: "pnl", label: "Realised", num: true, render: (t) => sig(paise(t.realized_paise)) },
        { key: "kind", label: "Kind", render: () => badge("SIMULATED FILL", "info") },
      ], d.today_trades || [], { empty: "No simulated fills today." }));
    } else {
      tableHost.replaceChildren(table([
        { key: "symbol", label: "Symbol" }, { key: "side", label: "Side" }, { key: "order_type", label: "Type" },
        { key: "quantity", label: "Qty", num: true }, { key: "reason", label: "Rejection reason" },
      ], d.rejected_orders || [], { empty: "No rejected paper orders." }));
    }
  };

  const segBar = h("div", { class: "pf-seg", role: "group", "aria-label": "Positions and orders view" });
  const paintSegBtns = () => segBar.replaceChildren(...[
    ["positions", `Positions (${(d.positions || []).length})`],
    ["pending", `Pending (${(d.pending_orders || []).length})`],
    ["fills", `Fills (${(d.today_trades || []).length})`],
    ["rejected", `Rejected (${(d.rejected_orders || []).length})`],
  ].map(([id, label]) => h("button", { type: "button", dataset: { testid: `seg-${id}` }, "aria-pressed": String(seg === id), onclick: () => { seg = id; paintSegBtns(); paintSegTable(); } }, label)));
  paintSegBtns();
  paintSegTable();

  const rotBody = h("div", { class: "pf-details-body" }, stateMsg("loading", "Expand to view rotation proposals & history…"));
  const rotDetails = h("details", {
    id: "pf-rotation-details",
    class: "pf-details",
    ontoggle: async (e) => {
      if (!e.target.open) return;
      const r = await safeRead("portfolio/rotations");
      if (r.error) { rotBody.replaceChildren(stateMsg("unavailable", `Rotation unavailable: ${r.error}`)); return; }
      const rd = r.data || {};
      const out = h("div", { class: "pf-result", role: "status" });
      const ok = h("input", { type: "checkbox" });
      const src = h("select", { "aria-label": "Source position" }, (d.positions || []).map((p) => h("option", { value: p.symbol }, p.symbol)));
      const rep = h("input", { type: "text", placeholder: "Replacement symbol", maxlength: 54, "aria-label": "Replacement symbol" });
      const qty = h("input", { type: "number", min: "1", value: "1", style: "width:70px", "aria-label": "Shares" });
      const form = h("form", {
        class: "pf-form",
        onsubmit: async (ev) => {
          ev.preventDefault();
          if (!ok.checked) { out.className = "pf-result refused"; out.textContent = "Tick authorization checkbox first."; return; }
          rotId ??= crypto.randomUUID();
          const res = await fetch("/api/portfolio/rotations", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ id: rotId, session_id: rd.session_id || "00000000-0000-0000-0000-000000000000", source_symbol: src.value, replacement_symbol: rep.value.trim(), quantity: qty.valueAsNumber }),
          });
          const j = await res.json().catch(() => ({}));
          out.className = `pf-result ${res.ok ? "ok" : "refused"}`;
          out.textContent = res.ok ? "Rotation authorized. Waiting for scanner & specialist validation." : `Refused (${res.status}): ${typeof j.detail === "string" ? j.detail : JSON.stringify(j.detail)}`;
          if (res.ok) rotId = null;
        },
      }, src, rep, qty, h("label", {}, ok, " Manual authorization (never auto-executes)"), h("button", { type: "submit", class: "pf-btn" }, "Request rotation"));
      rotBody.replaceChildren(
        h("p", { class: "pf-note" }, "Rotation suggestions account for statutory charges & slippage. Both exit and replacement require backend validation and 5/5 approvals."),
        form,
        out,
        table([
          { key: "source_symbol", label: "From" }, { key: "replacement_symbol", label: "To" }, { key: "quantity", label: "Qty", num: true },
          { key: "status", label: "Status", render: (x) => badge(ROT_STATE[x.status] || x.status, x.status === "COMPLETED" ? "pos" : "warn") },
          { key: "reason", label: "Reason / Impact" },
        ], rd.rotations || [], { empty: "No rotations recorded." }));
    },
  }, h("summary", {}, "Rotation Intelligence · Proposals & History"), rotBody);

  body.replaceChildren(
    statusBar(d),
    panel("Positions & Orders", [segBar, tableHost]),
    detailHost,
    rotDetails);
  if (subview("") === "rotation") rotDetails.open = true;
}

// ---- Section 3: Paper Trading ----
async function renderTrading(body) {
  const [pRes, dRes] = await Promise.all([safeRead("guardian/positions"), safeRead("dashboard")]);
  const d = pRes.data || {};
  const dash = dRes.data || {};
  body.replaceChildren(
    statusBar(d),
    panel("Paper Trading Desk", h("div", { style: "display:grid;gap:10px" },
      h("p", { class: "pf-note" }, "Uses the single shared Paper Order Ticket drawer (available from AI Research, Portfolio, and Position Sell actions). Orders execute strictly in local simulated PAPER MODE using integer-paise accounting, slippage, statutory charges, reservations, and idempotency."),
      h("dl", { class: "pf-dl" },
        h("dt", {}, "Supported order types"), h("dd", {}, "MARKET · LIMIT · STOP_LOSS · TARGET"),
        h("dt", {}, "Available paper cash"), h("dd", {}, fmtMoney(paise(d.available_cash_paise ?? (dash.cash != null ? dash.cash * 100 : null)))),
        h("dt", {}, "Reserved cash"), h("dd", {}, fmtMoney(paise(dash.reserved_cash_paise))),
        h("dt", {}, "Per-order buy cap"), h("dd", {}, dash.buy_cap != null ? fmtMoney(dash.buy_cap) : "—"),
        h("dt", {}, "Real broker orders"), h("dd", { class: "pf-neg" }, "PERMANENTLY LOCKED")),
      h("div", {}, h("button", { type: "button", class: "pf-btn primary", onclick: () => openPaperOrderTicket({ side: "BUY" }) }, "Open Paper Order Ticket")))));
}

// ---- Section 4: Performance (Paper fills strictly separated from Research Backtests) ----
function curveSvg(points) {
  const NS = "http://www.w3.org/2000/svg", W = 600, H = 150, P = 6;
  const ys = points.map((p) => p.y), lo = Math.min(0, ...ys), hi = Math.max(0, ...ys), span = hi - lo || 1;
  const x = (i) => P + (points.length < 2 ? 0 : (i * (W - 2 * P)) / (points.length - 1));
  const y = (v) => H - P - ((v - lo) / span) * (H - 2 * P);
  const el = (tag, attrs) => { const n = document.createElementNS(NS, tag); for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v); return n; };
  const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, class: "pf-curve", role: "img", "aria-label": "Cumulative realized net P&L" });
  svg.append(el("line", { x1: P, x2: W - P, y1: y(0), y2: y(0), class: "pf-zero" }),
    el("polyline", { points: points.map((p, i) => `${x(i)},${y(p.y)}`).join(" "), class: "pf-line", fill: "none" }));
  return svg;
}

const sourceKind = (src) => {
  const s = String(src || "").toUpperCase();
  if (s === "PAPER") return "info";
  if (s === "SYNTHETIC") return "neg";
  if (s === "SHADOW" || s === "BACKTEST") return "warn";
  return "";
};
const outcomeKind = (out) => {
  const s = String(out || "").toUpperCase();
  if (s === "ACCEPT_FOR_REVIEW") return "pos";
  if (s === "REJECT") return "neg";
  if (s === "INSUFFICIENT_DATA") return "warn";
  return "info";
};
const statusKind = (st) => {
  const s = String(st || "").toUpperCase();
  if (s === "PAPER_AUTHORIZED") return "pos";
  if (s === "SHADOW") return "warn";
  if (s === "REJECTED") return "neg";
  if (s === "RETIRED") return "";
  return "info";
};
const fmtRate = (v) => (v == null || Number.isNaN(+v) ? "—" : `${fmtNum(+v * 100, 1)}%`);
const isCriticalAgent = (name) => String(name || "").trim().toLowerCase() === "critical review";

function buildStrategyVersionsPanel(regRes, valRes, onRefresh) {
  if (regRes.error) {
    return panel("Strategy Versions & Rollback", stateMsg("unavailable", `Strategy registry unavailable: ${regRes.error}`));
  }
  const versions = Array.isArray(regRes.data)
    ? regRes.data
    : (regRes.data?.versions || regRes.data?.items || []);
  const trialCounts = regRes.data?.trial_counts || {};
  const validations = (!valRes.error && Array.isArray(valRes.data))
    ? valRes.data
    : (!valRes.error ? (valRes.data?.validations || valRes.data?.items || []) : []);

  const latestByVersion = new Map();
  const latestByStrategy = new Map();
  for (const v of validations) {
    if (!v || !v.strategy_id) continue;
    const vKey = `${v.strategy_id}::${v.candidate_version || ""}`;
    if (!latestByVersion.has(vKey)) latestByVersion.set(vKey, v);
    if (!latestByStrategy.has(v.strategy_id)) latestByStrategy.set(v.strategy_id, v);
  }

  const statusMsg = h("div", { class: "pf-result", role: "status", "aria-live": "polite" });

  const rollbackBtn = (row) => {
    const target = row.rollback_target;
    const btn = h("button", {
      type: "button",
      class: "pf-mini",
      disabled: !target,
      title: target ? `Rollback ${row.strategy_id} to ${target}` : "No rollback target available",
      onclick: async () => {
        if (!target) return;
        btn.disabled = true;
        statusMsg.className = "pf-result";
        statusMsg.textContent = `Rolling back ${row.strategy_id} to ${target}…`;
        try {
          const res = await fetch(`/api/learning/registry/${encodeURIComponent(row.strategy_id)}/rollback`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ reason: `Operator rollback from ${row.version} to ${target}` }),
          });
          const j = await res.json().catch(() => ({}));
          if (!res.ok) {
            statusMsg.className = "pf-result refused";
            statusMsg.textContent = `Rollback failed (${res.status}): ${typeof j.detail === "string" ? j.detail : "Request refused."}`;
            btn.disabled = false;
            return;
          }
          statusMsg.className = "pf-result ok";
          statusMsg.textContent = `Rolled back ${row.strategy_id} to ${target}.`;
          if (typeof onRefresh === "function") await onRefresh();
        } catch (err) {
          statusMsg.className = "pf-result refused";
          statusMsg.textContent = `Rollback failed: ${err?.message || err}`;
          btn.disabled = false;
        }
      },
    }, "Rollback");
    return btn;
  };

  const rows = versions.map((row) => {
    const vMatch = latestByVersion.get(`${row.strategy_id}::${row.version || ""}`);
    const sMatch = latestByStrategy.get(row.strategy_id);
    const val = vMatch || sMatch || null;
    const lineage = row.lineage_id || val?.report?.lineage_id || row.strategy_id;
    const trials = row.trial_count ?? trialCounts[lineage] ?? trialCounts[row.strategy_id] ?? val?.report?.trial_count ?? 0;
    const outcome = val?.outcome || val?.result || null;
    return { ...row, _trials: trials, _outcome: outcome };
  });

  const tbl = table([
    { key: "strategy_id", label: "Strategy ID" },
    { key: "horizon", label: "Horizon" },
    { key: "version", label: "Version" },
    { key: "status", label: "Status", render: (r) => badge(String(r.status || "—").replaceAll("_", " "), statusKind(r.status)) },
    { key: "data_source", label: "Source", render: (r) => badge(String(r.data_source || "UNKNOWN").toUpperCase(), sourceKind(r.data_source)) },
    { key: "_trials", label: "Trials", num: true, render: (r) => String(r._trials ?? 0) },
    { key: "_outcome", label: "Latest Validation", render: (r) => (r._outcome ? badge(String(r._outcome), outcomeKind(r._outcome)) : "—") },
    { key: "rollback", label: "Rollback", render: (r) => rollbackBtn(r) },
  ], rows, { empty: "No strategy versions registered yet." });

  return panel("Strategy Versions & Rollback", h("div", { class: "pf-learn-stack" },
    h("p", { class: "pf-note" }, "Lineage versions, trial counts, and deterministic validation outcomes. Rollback requires a recorded target version and is audited."),
    valRes.error ? h("p", { class: "pf-note pf-neg" }, `Validations unavailable: ${valRes.error}`) : null,
    statusMsg,
    h("div", { class: "pf-table-wrap", tabindex: "0", role: "region", "aria-label": "Strategy versions" }, tbl)));
}

function buildAccountabilityPanel(accRes) {
  if (accRes.error) {
    return panel("Per-Agent Accountability", stateMsg("unavailable", `Accountability unavailable: ${accRes.error}`));
  }
  const minCal = accRes.data?.min_calibration_sample ?? 100;
  const provSource = accRes.data?.data_source ? String(accRes.data.data_source).toUpperCase() : "SHADOW";
  const agentsMap = accRes.data?.agents || {};
  const agentRows = Array.isArray(agentsMap) ? agentsMap : Object.values(agentsMap);

  const regimeText = (byRegime) => {
    const entries = Object.entries(byRegime || {});
    if (!entries.length) return "—";
    return entries.map(([k, v]) => `${k}: ${v?.sample_count ?? 0}`).join(" · ");
  };

  const mainTbl = table([
    { key: "agent", label: "Agent" },
    { key: "sample_count", label: "Samples", num: true, render: (r) => String(r.sample_count ?? 0) },
    { key: "scored_count", label: "Scored", num: true, render: (r) => String(r.scored_count ?? 0) },
    { key: "brier_score", label: "Brier", num: true, render: (r) => (isCriticalAgent(r.agent) || r.brier_score == null ? "—" : fmtNum(r.brier_score, 4)) },
    {
      key: "hit_vs_base",
      label: "Hit / Base (or Risks)",
      render: (r) => {
        if (isCriticalAgent(r.agent)) {
          const mat = r.risks_materialized ?? 0;
          const tot = r.flagged_risks_total ?? 0;
          const prec = r.risk_precision != null ? ` (${fmtRate(r.risk_precision)})` : "";
          return `${mat} / ${tot}${prec}`;
        }
        return `${fmtRate(r.hit_rate)} / ${fmtRate(r.base_rate)}`;
      },
    },
    { key: "abstention_rate", label: "Abstain", num: true, render: (r) => fmtRate(r.abstention_rate) },
    {
      key: "calibration_status",
      label: "Calibration",
      render: (r) => {
        const ok = r.calibration_status === "OK" && (r.scored_count ?? 0) >= 100;
        const label = ok ? "OK" : (r.calibration_status || "INSUFFICIENT_SAMPLE");
        return badge(label, ok ? "pos" : "warn");
      },
    },
    { key: "by_regime", label: "Regimes", render: (r) => regimeText(r.by_regime) },
  ], agentRows, { empty: "No agent predictions recorded yet." });

  const calibratedAgents = agentRows.filter(
    (r) => !isCriticalAgent(r.agent)
      && r.calibration_status === "OK"
      && (r.scored_count ?? 0) >= 100
      && Array.isArray(r.calibration_deciles)
      && r.calibration_deciles.length > 0
  );

  const decileBlocks = calibratedAgents.map((r) => h("div", { class: "pf-cal-block" },
    h("h3", { class: "pf-subhead" }, `${r.agent} · Calibration deciles (n=${r.scored_count})`),
    h("div", { class: "pf-table-wrap", tabindex: "0", role: "region", "aria-label": `${r.agent} calibration deciles` },
      table([
        { key: "bin", label: "Probability bin", render: (d) => `${fmtNum(d.low * 100, 0)}%–${fmtNum(d.high * 100, 0)}%` },
        { key: "count", label: "Count", num: true, render: (d) => String(d.count ?? 0) },
        { key: "mean_probability", label: "Mean prob", num: true, render: (d) => fmtRate(d.mean_probability) },
        { key: "observed_rate", label: "Observed rate", num: true, render: (d) => fmtRate(d.observed_rate) },
      ], r.calibration_deciles, { empty: "No decile bins." }))));

  return panel("Per-Agent Accountability", h("div", { class: "pf-learn-stack" },
    h("p", { class: "pf-note" },
      badge(provSource, sourceKind(provSource)),
      " Agents are scored against their own predictions — never by trade P&L. ",
      `Calibration deciles unlock at ≥ ${minCal} scored samples.`),
    h("div", { class: "pf-table-wrap", tabindex: "0", role: "region", "aria-label": "Per-agent accountability" }, mainTbl),
    decileBlocks.length ? h("div", { class: "pf-cal-grid" }, decileBlocks) : null));
}

async function renderPerformance(body) {
  const days = RANGES.find(([k]) => k === range)?.[1] || 30;
  const q = `from=${ist(days - 1)}&to=${ist()}`;
  const [fillsRes, mirrorRes, regRes, valRes, accRes] = await Promise.all([
    safeRead(`portfolio/journal/export?format=json&${q}`),
    safeRead(`portfolio/performance-mirror?${q}`),
    safeRead("learning/registry"),
    safeRead("learning/validations"),
    safeRead("learning/accountability"),
  ]);
  const closed = (fillsRes.data || []).filter((x) => x.record_type === "FILL" && x.net_pnl_paise != null);

  let run = 0, peak = 0, dd = 0;
  const pts = closed.map((r) => { run += r.net_pnl_paise; peak = Math.max(peak, run); dd = Math.max(dd, peak - run); return { y: run / 100 }; });
  const s = mirrorRes.data?.summary;

  const rangeBar = h("div", { class: "pf-range", role: "group", "aria-label": "Performance range" },
    RANGES.map(([lbl]) => h("button", { type: "button", "aria-pressed": String(lbl === range), onclick: () => { range = lbl; renderPerformance(body); } }, lbl)));

  const btBody = h("div", { class: "pf-details-body" }, stateMsg("loading", "Expand to view research-only backtests & walk-forward results…"));
  const btDetails = h("details", {
    class: "pf-details",
    ontoggle: async (e) => {
      if (!e.target.open) return;
      const [wf, edge] = await Promise.all([safeRead("strategies/walk-forward"), safeRead("order-flow/edge?days=30")]);
      btBody.replaceChildren(
        h("p", { class: "pf-note" }, badge("SIMULATION — RESEARCH ONLY", "warn"), " Historical backtests are NEVER mixed into actual paper-trading P&L."),
        table([
          { key: "symbol", label: "Symbol" }, { key: "source", label: "Data source" },
          { key: "result", label: "Result", render: (r) => badge(String(r.result || "").replaceAll("_", " "), "info") },
          { key: "net", label: "Holdout net", num: true, render: (r) => fmtPct(r.challenger?.net_return_pct) },
          { key: "dd", label: "Drawdown", num: true, render: (r) => (r.challenger?.drawdown_pct == null ? "—" : `${fmtNum(r.challenger.drawdown_pct)}%`) },
          { key: "trades", label: "Trades", num: true, render: (r) => r.challenger?.trades ?? "—" },
        ], wf.data || [], { empty: "No walk-forward studies recorded yet." }),
        edge.data ? h("p", { class: "pf-note" }, `Order Flow alert outcomes (30d): ${edge.data.outcomes?.total_outcomes ?? 0} · Target first: ${edge.data.outcomes?.target_first ?? 0} · Stop first: ${edge.data.outcomes?.stop_first ?? 0}`) : null);
    },
  }, h("summary", {}, "Simulation · Walk-Forward & Order Flow Backtests (Separate from Paper)"), btBody);

  const stressBody = h("div", { class: "pf-details-body" });
  const stressOut = h("div", {});
  const scenSel = h("select", {}, [["nifty_drop_5", "Market −5%"], ["nifty_drop_10", "Market −10%"], ["nifty_drop_20", "Market −20%"]].map(([v, l]) => h("option", { value: v }, l)));
  stressBody.append(
    h("form", { class: "pf-form", onsubmit: async (e) => {
      e.preventDefault();
      stressOut.replaceChildren(stateMsg("loading", "Running illustrative stress test…"));
      const res = await fetch("/api/portfolio/stress-test", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ scenario: scenSel.value }) });
      const d = await res.json().catch(() => ({}));
      if (!res.ok) { stressOut.replaceChildren(stateMsg("unavailable", d.detail || "Stress test unavailable.")); return; }
      stressOut.replaceChildren(h("p", { class: "pf-note" }, `Current: ${fmtMoney(paise(d.current_equity))} · Stressed: ${fmtMoney(paise(d.stressed_equity))} · Loss: ${fmtMoney(paise(d.equity_loss))} (illustrative beta 1)`));
    } }, h("label", {}, "Scenario ", scenSel), h("button", { type: "submit", class: "pf-btn" }, "Run stress test")),
    stressOut);
  const stressDetails = h("details", { class: "pf-details" }, h("summary", {}, "Simulation · Portfolio Stress Test (Illustrative)"), stressBody);

  body.replaceChildren(
    rangeBar,
    h("div", { class: "ws-metrics pf-metrics" },
      metric("Net realized", closed.length ? fmtMoney(paise(run)) : "—", tone(run) === "pos" ? "pf-pos" : tone(run) === "neg" ? "pf-neg" : ""),
      metric("Win rate", s?.win_rate_pct != null ? `${fmtNum(s.win_rate_pct, 1)}%` : "Not enough data"),
      metric("Profit factor", s?.profit_factor != null ? fmtNum(s.profit_factor) : "Not enough data"),
      metric("Max drawdown", closed.length ? fmtMoney(paise(-dd)) : "—", dd ? "pf-neg" : ""),
      metric("Closed fills", String(closed.length)),
      metric("Avg win / loss", s?.average_win_paise != null || s?.average_loss_paise != null ? `${s?.average_win_paise != null ? fmtMoney(paise(s.average_win_paise)) : "—"} / ${s?.average_loss_paise != null ? fmtMoney(paise(s.average_loss_paise)) : "—"}` : "—")),
    panel("Realized Paper Equity Curve (After Costs)", closed.length ? curveSvg(pts) : stateMsg("empty", `No closed paper fills in the ${range} range.`)),
    btDetails,
    stressDetails,
    buildStrategyVersionsPanel(regRes, valRes, () => renderPerformance(body)),
    buildAccountabilityPanel(accRes));
}

async function render(host, force = false) {
  if (!host) return;
  const sec = activeSection();
  const body = h("div", { style: "display:grid;gap:var(--gap)" }, stateMsg("loading", "Loading portfolio…"));
  host.replaceChildren(
    h("header", { class: "pf-head" },
      h("h1", {}, "Portfolio"),
      badge("PAPER MODE", "info"),
      badge("REAL BROKER LOCKED", "warn"),
      h("span", { class: "pf-note" }, "Single source of truth for paper holdings, execution, performance & risk.")),
    tabs("portfolio", SECTIONS, sec),
    body);
  if (sec === "overview") await renderOverview(body, force);
  else if (sec === "positions") await renderPositions(body, force);
  else if (sec === "trading") await renderTrading(body);
  else await renderPerformance(body);
}

onView("portfolio", (r) => { root = r; return render(r); });
window.addEventListener("nexus:paper-order-updated", () => {
  if (document.documentElement.dataset.nexusWorkspace === "portfolio") render(root, true);
});
poll("portfolio", () => {
  if (root && document.documentElement.dataset.nexusWorkspace === "portfolio" && !document.activeElement?.closest?.("#ws-portfolio input, #ws-portfolio select")) {
    render(root);
  }
}, 15000, ["portfolio", "guardian", "lab"]);
