import { h, panel, table, metric, badge, stateMsg, tabs, subview, onView, poll, safeRead, selectSymbol,
  fmtNum, fmtPct, fmtMoney, fmtTime, tone } from "/assets/ws/ui.js";
import { mountGatePanel } from "/assets/ws/gate-panel.js";
import { loadRisks, riskBadge, riskList } from "/assets/ws/news-ui.js";

const VIEWS = [["paper", "Paper positions"], ["real", "Real holdings"], ["rotation", "Rotation"], ["risk", "Risk"]];
const ROT_STATE = { EXIT_RESERVED: "Awaiting approval to sell", PROCEEDS_RESERVED: "Sale confirmed, validating replacement",
  COMPLETED: "Completed", CANCELLED: "Cancelled" };
let root, built = "", selected = null, slots = {}, cache = {}, newsRisks = { error: "not loaded" };
const paise = (v) => (v == null ? null : v / 100);
const pnlOf = (p) => (p.mark == null ? null : p.quantity * (p.mark - p.average_price));
const days = (iso) => {
  if (!iso) return null;
  const d = new Date(/[zZ]|[+-]\d\d:?\d\d$/.test(iso) ? iso : iso + "Z");
  if (Number.isNaN(d.getTime())) return null;
  const mins = Math.max(0, (Date.now() - d.getTime()) / 60000);
  return mins < 90 ? `${Math.round(mins)} min` : mins < 2880 ? `${(mins / 60).toFixed(1)} h` : `${Math.floor(mins / 1440)} d`;
};
const sig = (v) => h("span", { class: `g-${tone(v) || "flat"}` }, v == null ? "—" : fmtNum(v));
const err = (e, what) => stateMsg("unavailable", `${what} unavailable: ${e}`);
const termLink = (sym) => h("a", { href: "#terminal", class: "g-link", onclick: () => selectSymbol(sym) }, "Open in Terminal");

// ---- shell -------------------------------------------------------------------------------------
function shell(sub) {
  slots = {};
  const body = { paper: paperShell, real: realShell, rotation: rotationShell, risk: riskShell }[sub]();
  root.replaceChildren(
    h("header", { class: "g-head" }, h("h1", {}, "Portfolio Guardian"),
      badge("PAPER MODE", "info"), h("span", { class: "g-note" }, "Orders and protective exits live in the Terminal.")),
    tabs("guardian", VIEWS, sub), body);
  built = sub;
}
const slot = (name, extra = {}) => (slots[name] = h("div", { class: "g-slot", ...extra }, stateMsg("loading", "Loading…")));

function paperShell() {
  const detail = slot("detail");
  detail.replaceChildren(stateMsg("empty", "Select a position to see its investor gate status."));
  return h("div", { class: "g-stack" }, slot("totals"),
    panel("Open paper positions", slot("table")),
    h("div", { class: "ws-grid" }, panel("Concentration by sector", slot("sectors")), panel("Position detail and gate", detail)));
}
const realShell = () => h("div", { class: "g-stack" }, h("div", { class: "g-real-banner", role: "note" },
  badge("REAL", "warn"), " Your recorded holdings. Read-only here and separate from the paper account. Edit them in the Holdings classic view."),
  slot("totals"), h("div", { class: "g-real" }, panel("Recorded holdings", slot("table")), panel("Broker snapshot", slot("broker"))));
const rotationShell = () => h("div", { class: "g-stack" }, slot("note"),
  h("div", { class: "ws-grid" }, panel("Candidates", slot("candidates")), panel("Propose a rotation", slot("form"))),
  panel("Proposals and history", slot("history")));
const riskShell = () => h("div", { class: "g-stack" }, slot("metrics"), h("div", { class: "ws-grid" }, panel("Limits", slot("limits")), panel("Exposure", slot("exposure"))));

// ---- paper ---------------------------------------------------------------------------------------
function renderPaper(r) {
  if (r.error) { for (const k of ["totals", "table", "sectors"]) slots[k].replaceChildren(err(r.error, "Paper positions")); return; }
  const d = r.data, rows = d.positions;
  cache.paper = d;
  const withMark = rows.filter((p) => p.mark != null);
  const pnl = withMark.reduce((s, p) => s + pnlOf(p), 0);
  const cost = withMark.reduce((s, p) => s + p.quantity * p.average_price, 0);
  slots.totals.replaceChildren(h("div", { class: "ws-metrics" },
    metric("Equity", fmtMoney(d.equity)), metric("Cash", fmtMoney(d.cash)),
    metric("Market value", fmtMoney(d.market_value)),
    metric("Unrealised P&L", withMark.length ? fmtMoney(pnl) : "—", tone(pnl) === "pos" ? "g-pos" : tone(pnl) === "neg" ? "g-neg" : ""),
    metric("Return on cost", withMark.length && cost ? fmtPct(100 * pnl / cost) : "—"),
    metric("Positions", String(rows.length))));
  slots.table.replaceChildren(table([
    { key: "symbol", label: "Symbol", render: (p) => h("button", { class: "g-sym", "aria-pressed": String(selected === p.symbol), onclick: () => pick(p.symbol) }, p.symbol) },
    { key: "quantity", label: "Qty", num: true },
    { key: "average_price", label: "Avg price", num: true, render: (p) => fmtNum(p.average_price) },
    { key: "mark", label: "Last", num: true, render: (p) => (p.mark == null ? "stale" : fmtNum(p.mark)) },
    { key: "pnl", label: "Unrealised", num: true, render: (p) => sig(pnlOf(p)) },
    { key: "pct", label: "%", num: true, render: (p) => (p.mark == null ? "—" : h("span", { class: `g-${tone(p.mark - p.average_price) || "flat"}` }, fmtPct(100 * (p.mark / p.average_price - 1)))) },
    { key: "held", label: "Held", render: (p) => days(p.opened_at) || "—" },
    { key: "entry", label: "Entry decision / thesis", render: (p) => h("span", {},
      p.decision ? `${p.decision.action} · score ${fmtNum(p.decision.score, 0)} (#${p.decision.id})` : (p.origin === "MANUAL" ? "Manual order" : "No decision on record"),
      p.thesis ? h("small", { class: "g-sub" }, p.thesis) : null) },
    { key: "prot", label: "Stop / target", render: (p) => (p.stop == null ? h("span", { class: "g-sub" }, "none recorded") : `${fmtNum(p.stop)} / ${fmtNum(p.target)}`) },
    { key: "news", label: "News risk", render: (p) => riskBadge(newsRisks, p.symbol) },
    { key: "act", label: "", render: (p) => termLink(p.symbol) },
  ], rows, { empty: "No open paper positions. Place a paper order from the Terminal after the investor gate passes.", caption: "Open paper positions" }));
  const weights = {};
  for (const p of withMark) { const s = p.sector || "Unclassified"; weights[s] = (weights[s] || 0) + p.quantity * p.mark; }
  const total = Object.values(weights).reduce((a, b) => a + b, 0);
  slots.sectors.replaceChildren(!total ? stateMsg("empty", rows.length ? "No marked positions to weigh." : "No positions to weigh.") :
    h("div", {}, Object.entries(weights).sort((a, b) => b[1] - a[1]).map(([s, v]) => h("div", { class: "g-bar" },
      h("span", {}, s), h("div", { class: "g-track" }, h("i", { style: `width:${(100 * v / total).toFixed(1)}%` })), h("strong", {}, `${(100 * v / total).toFixed(1)}%`))),
      weights.Unclassified ? h("p", { class: "g-sub" }, "Unclassified: the instrument catalogue has no sector for these symbols yet.") : null));
}
function pick(symbol) {
  selected = symbol;
  for (const b of root.querySelectorAll(".g-sym")) b.setAttribute("aria-pressed", String(b.textContent === symbol));
  const p = cache.paper?.positions.find((x) => x.symbol === symbol);
  slots.detail.replaceChildren(h("div", { class: "g-detail" }, h("h3", {}, symbol),
    p ? h("p", { class: "g-sub" }, `Opened ${fmtTime(p.opened_at)}. ${p.thesis || "No thesis stored."}`) : null, termLink(symbol), h("h4", {}, "News risk"), riskList(newsRisks, symbol), h("div", { class: "g-gate" })));
  mountGatePanel(slots.detail.querySelector(".g-gate"), symbol);
}

// ---- real ----------------------------------------------------------------------------------------
function renderReal(r) {
  if (r.error) { for (const k of ["totals", "table", "broker"]) slots[k].replaceChildren(err(r.error, "Real holdings")); return; }
  const { recorded, broker } = r.data;
  slots.totals.replaceChildren(h("div", { class: "ws-metrics" }, metric("Invested", fmtMoney(paise(recorded.invested_paise))),
    metric("Value", recorded.value_paise == null ? "—" : fmtMoney(paise(recorded.value_paise))), metric("Marked", `${recorded.marked} / ${recorded.rows.length}`)));
  slots.table.replaceChildren(table([
    { key: "symbol", label: "Symbol" }, { key: "company", label: "Company", render: (x) => x.company || "—" },
    { key: "quantity", label: "Qty", num: true }, { key: "a", label: "Avg price", num: true, render: (x) => fmtMoney(paise(x.average_paise)) },
    { key: "m", label: "Mark", num: true, render: (x) => (x.mark_paise == null ? "—" : fmtMoney(paise(x.mark_paise))) },
    { key: "u", label: "Unrealised", num: true, render: (x) => sig(paise(x.unrealized_paise)) },
    { key: "r", label: "Return", num: true, render: (x) => fmtPct(x.return_pct) },
    { key: "w", label: "Weight", num: true, render: (x) => (x.weight_pct == null ? "—" : `${x.weight_pct}%`) },
    { key: "d", label: "Held", render: (x) => (x.holding_days == null ? "—" : `${x.holding_days} d`) },
    { key: "t", label: "Thesis", render: (x) => x.thesis || "—" },
    { key: "n", label: "News risk", render: (x) => riskBadge(newsRisks, x.symbol) },
  ], recorded.rows, { empty: "No recorded holdings. Add them from the Holdings classic view.", caption: "Recorded real holdings" }));
  const msg = { DISCONNECTED: "The Upstox connection is disconnected.", STATIC_IP_REQUIRED: "A static IP must be registered with Upstox.",
    NOT_SYNCED: "No broker snapshot has been requested.", SYNCED: "Broker snapshot retrieved.", FAILED: broker.message || "The last refresh failed." };
  slots.broker.replaceChildren(h("p", {}, badge(broker.status, broker.status === "SYNCED" ? "pos" : "warn"), " ", msg[broker.status] || ""),
    broker.last_success ? h("p", { class: "g-sub" }, `Last success ${fmtTime(broker.last_success)}`) : null,
    broker.rows ? h("p", { class: "g-sub" }, `${broker.rows.length} broker rows in the snapshot.`) : null);
}

// ---- rotation ------------------------------------------------------------------------------------
let rotId = null;
function renderRotation(r, paper) {
  if (r.error) { for (const k of ["note", "candidates", "history"]) slots[k].replaceChildren(err(r.error, "Rotation")); return; }
  const d = r.data;
  cache.rot = d;
  slots.note.replaceChildren(d.session_id ? "" : stateMsg("unavailable", "Rotation needs an authorized real-data paper session with an eligible managed intraday position. The backend decides; requests below show its answer."));
  slots.candidates.replaceChildren(table([{ key: "symbol", label: "Eligible source" }, { key: "quantity", label: "Shares", num: true }],
    d.eligible_positions, { empty: "No position is currently eligible for rotation.", caption: "Rotation candidates" }));
  if (!slots.form.querySelector("form")) buildForm();
  const sel = slots.form.querySelector("select"), prior = sel.value;
  const syms = (paper?.positions || []).map((p) => p.symbol);
  sel.replaceChildren(...syms.map((s) => h("option", { value: s }, s)));
  if (syms.includes(prior)) sel.value = prior;
  slots.history.replaceChildren(table([
    { key: "source_symbol", label: "From" }, { key: "replacement_symbol", label: "To" }, { key: "quantity", label: "Shares", num: true },
    { key: "status", label: "Status", render: (x) => badge(ROT_STATE[x.status] || x.status, x.status === "COMPLETED" ? "pos" : x.status === "CANCELLED" ? "neg" : "warn") },
    { key: "proceeds", label: "Proceeds", num: true, render: (x) => fmtMoney(paise(x.proceeds)) },
    { key: "reason", label: "Reason", render: (x) => x.reason || (x.comparison ? `${x.comparison.samples} paired sessions, lower-quartile modeled advantage ${fmtMoney(paise(x.comparison.worst_quartile_advantage_paise))}` : `Expires ${fmtTime(x.expires)}`) },
    { key: "created", label: "Created", render: (x) => fmtTime(x.created) },
    { key: "act", label: "", render: (x) => (x.status === "EXIT_RESERVED" || x.status === "PROCEEDS_RESERVED"
      ? h("button", { type: "button", onclick: (e) => cancelRot(x, e.target) }, "Cancel") : null) },
  ], d.rotations, { empty: "No rotations recorded.", caption: "Rotation history" }));
}
function buildForm() {
  const out = h("div", { class: "g-result", role: "status", "aria-live": "polite" });
  const ok = h("input", { type: "checkbox", id: "g-rot-ok" });
  const src = h("select", { id: "g-rot-src", "aria-label": "Source position" });
  const rep = h("input", { type: "text", id: "g-rot-rep", placeholder: "Replacement symbol", "aria-label": "Replacement symbol", maxlength: "54", autocomplete: "off" });
  const qty = h("input", { type: "number", id: "g-rot-qty", min: "1", value: "1", "aria-label": "Shares" });
  const form = h("form", { class: "g-form" }, src, rep, qty,
    h("label", {}, ok, " I authorize this paper rotation; the engine may sell and reinvest after independent approval."),
    h("button", { type: "submit" }, "Request rotation"), out,
    h("p", { class: "g-sub" }, "Sells go through the same backend checks as any paper order. Nothing here bypasses them."));
  form.addEventListener("input", () => { rotId = null; });
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!ok.checked) { out.textContent = "Tick the authorization box first."; return; }
    rotId ??= crypto.randomUUID();
    const res = await fetch("/api/portfolio/rotations", { method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ id: rotId, session_id: cache.rot?.session_id || "00000000-0000-0000-0000-000000000000",
        source_symbol: src.value, replacement_symbol: rep.value.trim(), quantity: qty.valueAsNumber }) });
    const body = await res.json().catch(() => ({}));
    out.className = `g-result ${res.ok ? "ok" : "refused"}`;
    out.textContent = res.ok ? "Rotation authorized. Waiting for the scanner and specialist review."
      : `Refused by backend (${res.status}): ${typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail)}`;
    if (res.ok) { rotId = null; refresh(); }
  });
  slots.form.replaceChildren(form);
}
async function cancelRot(x, btn) {
  btn.disabled = true;
  const res = await fetch(`/api/portfolio/rotations/${x.id}/cancel`, { method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ version: x.version }) });
  const body = await res.json().catch(() => ({}));
  if (!res.ok) { btn.disabled = false; btn.after(h("small", { class: "g-sub", role: "alert" }, ` ${body.detail || res.status}`)); } else refresh();
}

// ---- risk ----------------------------------------------------------------------------------------
function renderRisk(dash, paper, eng) {
  if (dash.error) { for (const k of ["metrics", "limits", "exposure"]) slots[k].replaceChildren(err(dash.error, "Risk data")); return; }
  const d = dash.data, rows = paper?.positions || [];
  const dd = d.equity == null ? null : 100 * (d.equity / d.starting_capital - 1);
  const realized = paise(d.realized_net_paise);
  slots.metrics.replaceChildren(h("div", { class: "ws-metrics" },
    metric("Equity vs start", dd == null ? "—" : fmtPct(dd), dd < 0 ? "g-neg" : dd > 0 ? "g-pos" : ""),
    metric("Cash", fmtMoney(d.cash)), metric("Available cash", fmtMoney(paise(d.available_cash_paise))),
    metric("Reserved cash", fmtMoney(paise(d.reserved_cash_paise))), metric("Realised net", fmtMoney(realized), realized < 0 ? "g-neg" : ""),
    metric("Emergency stop", d.emergency_stop ? "ACTIVE" : "off", d.emergency_stop ? "g-neg" : "")));
  const exposed = rows.filter((p) => p.mark != null).reduce((s, p) => s + p.quantity * p.mark, 0);
  const biggest = rows.filter((p) => p.mark != null).sort((a, b) => b.quantity * b.mark - a.quantity * a.mark)[0];
  const managed = eng.data?.managed_positions || [];
  slots.limits.replaceChildren(h("dl", { class: "g-dl" },
    h("dt", {}, "Per-trade buy cap"), h("dd", {}, fmtMoney(d.buy_cap)),
    h("dt", {}, "Starting capital"), h("dd", {}, fmtMoney(d.starting_capital)),
    h("dt", {}, "Fee rate"), h("dd", {}, `${(d.fee_rate * 100).toFixed(3)}%`),
    h("dt", {}, "Positions with a protective stop"), h("dd", {}, `${managed.length} of ${rows.length}`),
    h("dt", {}, "Peak-to-trough drawdown"), h("dd", {}, "Not recorded by the backend; shown above as equity versus starting capital.")));
  slots.exposure.replaceChildren(!rows.length ? stateMsg("empty", "No open positions, so no exposure.") : h("dl", { class: "g-dl" },
    h("dt", {}, "Gross exposure"), h("dd", {}, fmtMoney(exposed)),
    h("dt", {}, "Share of equity"), h("dd", {}, d.equity ? `${(100 * exposed / d.equity).toFixed(1)}%` : "—"),
    h("dt", {}, "Largest position"), h("dd", {}, biggest ? `${biggest.symbol} ${(100 * biggest.quantity * biggest.mark / exposed).toFixed(1)}% of exposure` : "—"),
    h("dt", {}, "Unmarked (stale) positions"), h("dd", {}, String(rows.filter((p) => p.mark == null).length))));
}

// ---- data loop -----------------------------------------------------------------------------------
async function refresh() {
  if (!root || document.documentElement.dataset.nexusWorkspace !== "guardian") return;
  const sub = VIEWS.some(([id]) => id === subview("paper")) ? subview("paper") : "paper";
  if (built !== sub) shell(sub);
  if (sub === "paper" || sub === "real") newsRisks = await loadRisks();
  if (sub === "paper") renderPaper(await safeRead("guardian/positions"));
  else if (sub === "real") renderReal(await safeRead("holdings"));
  else if (sub === "rotation") {
    const [r, p] = await Promise.all([safeRead("portfolio/rotations"), safeRead("guardian/positions")]);
    if (built === "rotation") renderRotation(r, p.data);
  } else {
    const [dash, p, eng] = await Promise.all([safeRead("dashboard"), safeRead("guardian/positions"), safeRead("engine")]);
    if (built === "risk") renderRisk(dash, p.data, eng);
  }
}
onView("guardian", (r) => { root = r; return refresh(); });
poll("guardian", refresh, 10000, "guardian");
