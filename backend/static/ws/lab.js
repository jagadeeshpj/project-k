import { h, panel, table, metric, badge, stateMsg, tabs, subview, onView, safeRead, fmtNum, fmtPct, fmtTime } from "/assets/ws/ui.js";

const SUBS = [["performance", "Performance"], ["outcomes", "Outcomes"], ["backtest", "Backtest"], ["stress", "Stress"], ["sessions", "Sessions"]];
const RANGES = [["1D", 1], ["7D", 7], ["30D", 30], ["1Y", 365], ["Inception", 3650]]; // API caps a reporting range at ten years
let range = "30D";
const NOT_ENOUGH = "Not enough data";

const rupees = (paise) => (paise == null ? "—" : `₹${fmtNum(paise / 100)}`);
const ist = (offsetDays = 0) => new Date(Date.now() - offsetDays * 864e5).toLocaleDateString("sv-SE", { timeZone: "Asia/Kolkata" });
const kind = (v) => (v > 0 ? "pos" : v < 0 ? "neg" : "");
const query = () => `from=${ist(RANGES.find(([k]) => k === range)[1] - 1)}&to=${ist()}`;
const note = (text) => h("p", { class: "lab-note" }, text);
async function post(path, body) {
  try {
    const res = await fetch(`/api/${path}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body), cache: "no-store" });
    const data = await res.json();
    if (!res.ok) throw new Error(typeof data.detail === "string" ? data.detail : `Request failed (${res.status})`);
    return { data };
  } catch (error) { return { error: error.message || String(error) }; }
}
const failed = (r) => stateMsg("unavailable", `Unavailable: ${r.error}`);

onView("lab", async (root) => {
  const sub = SUBS.some(([id]) => id === subview("performance")) ? subview("performance") : "performance";
  const body = h("div", { class: "lab-body" }, stateMsg("loading", "Loading..."));
  const rangeBar = h("div", { class: "lab-range", role: "group", "aria-label": "Range" }, RANGES.map(([label]) =>
    h("button", { type: "button", class: "lab-chip", "aria-pressed": String(label === range), onclick: () => { range = label; renderInto(); } }, label)));
  const refresh = h("button", { type: "button", class: "lab-chip", onclick: () => renderInto() }, "Refresh");
  root.replaceChildren(h("div", { class: "lab-head" }, tabs("lab", SUBS, sub), sub === "performance" || sub === "outcomes" ? rangeBar : null, refresh), body);
  async function renderInto() {
    for (const b of rangeBar.children) b.setAttribute("aria-pressed", String(b.textContent === range));
    body.replaceChildren(stateMsg("loading", "Loading..."));
    body.replaceChildren(await VIEWS[sub]());
  }
  await renderInto();
});

// Closed (exit) fills in range; every figure below derives from these real paper fills.
async function closedFills() {
  const r = await safeRead(`portfolio/journal/export?format=json&${query()}`);
  if (r.error) return r;
  return { data: r.data.filter((x) => x.record_type === "FILL" && x.net_pnl_paise != null) };
}

function curve(points) {
  const NS = "http://www.w3.org/2000/svg", W = 600, H = 160, P = 6;
  const ys = points.map((p) => p.y), lo = Math.min(0, ...ys), hi = Math.max(0, ...ys), span = hi - lo || 1;
  const x = (i) => P + (points.length < 2 ? 0 : (i * (W - 2 * P)) / (points.length - 1)), y = (v) => H - P - ((v - lo) / span) * (H - 2 * P);
  const el = (tag, attrs) => { const n = document.createElementNS(NS, tag); for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v); return n; };
  const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, class: "lab-curve", role: "img", "aria-label": "Cumulative realized net P&L after each closed fill" });
  svg.append(el("line", { x1: P, x2: W - P, y1: y(0), y2: y(0), class: "lab-zero" }),
    el("polyline", { points: points.map((p, i) => `${x(i)},${y(p.y)}`).join(" "), class: "lab-line", fill: "none" }));
  return svg;
}

const VIEWS = {
  async performance() {
    const [fills, mirror] = await Promise.all([closedFills(), safeRead(`portfolio/performance-mirror?${query()}`)]);
    if (fills.error) return failed(fills);
    const rows = fills.data;
    if (!rows.length) return panel("Performance", stateMsg("empty", `No closed paper fills in the ${range} range. ${NOT_ENOUGH} for returns, win rate, profit factor or drawdown.`));
    let run = 0, peak = 0, drawdown = 0;
    const points = rows.map((r) => { run += r.net_pnl_paise; peak = Math.max(peak, run); drawdown = Math.max(drawdown, peak - run); return { y: run / 100 }; });
    const s = mirror.data?.summary;
    return h("div", { class: "lab-stack" },
      h("div", { class: "ws-metrics" },
        metric("Net realized", rupees(run), kind(run)),
        metric("Win rate", s?.win_rate_pct == null ? NOT_ENOUGH : `${fmtNum(s.win_rate_pct, 1)}%`),
        metric("Profit factor", s?.profit_factor == null ? NOT_ENOUGH : fmtNum(s.profit_factor)),
        metric("Max drawdown", rupees(-drawdown), drawdown ? "neg" : ""),
        metric("Closed fills", String(rows.length)),
        metric("Return %", NOT_ENOUGH)),
      panel("Realized equity curve", [curve(points), note("Cumulative realized net P&L (after charges) per closed paper fill. Open-position marks are excluded and no starting-capital history is recorded, so a percentage return is not computed.")]),
      mirror.error ? failed(mirror) : null);
  },

  async outcomes() {
    const [fills, decisions] = await Promise.all([closedFills(), safeRead("decisions")]);
    const closed = fills.error ? failed(fills) : table([
      { key: "date", label: "Date" }, { key: "symbol", label: "Symbol" }, { key: "side", label: "Side" },
      { key: "outcome", label: "Outcome", render: (r) => badge(r.outcome, r.outcome === "WIN" ? "pos" : r.outcome === "LOSS" ? "neg" : "") },
      { key: "net_pnl_paise", label: "Net P&L", num: true, render: (r) => rupees(r.net_pnl_paise) },
      { key: "setup_score", label: "Setup score", num: true, render: (r) => (r.setup_score == null ? "—" : fmtNum(r.setup_score, 0)) },
      { key: "trade_reason", label: "Reason" }], fills.data.slice().reverse(), { empty: `No closed paper fills in the ${range} range.` });
    const recent = decisions.error ? failed(decisions) : table([
      { key: "created_at", label: "Time", render: (r) => fmtTime(r.created_at) }, { key: "symbol", label: "Symbol" },
      { key: "action", label: "Action" }, { key: "score", label: "Score", num: true, render: (r) => fmtNum(r.score, 0) }],
      decisions.data.slice(0, 25), { empty: "No decisions recorded." });
    return h("div", { class: "lab-stack" }, panel("Closed trades and outcomes", closed),
      panel("Recent decisions", [recent, note("Decisions are not linked to later price outcomes in the stored data, so per-decision hit rate shows: " + NOT_ENOUGH + ".")]));
  },

  async backtest() {
    const hist = await safeRead("strategies/walk-forward");
    const out = h("div", { class: "lab-result" });
    const f = h("form", { class: "lab-form", onsubmit: async (e) => {
      e.preventDefault();
      const v = Object.fromEntries(new FormData(f));
      out.replaceChildren(stateMsg("loading", "Evaluating chronological folds..."));
      const r = await post("strategies/walk-forward", { symbol: v.symbol.trim().toUpperCase(), start: v.start, end: v.end });
      out.replaceChildren(r.error ? failed(r) : stateMsg("empty", `${r.data.symbol}: ${r.data.result.replaceAll("_", " ")}. Reload the list to see it.`));
    } },
      h("label", {}, "Symbol", h("input", { name: "symbol", value: "INFY", required: true, maxlength: 50 })),
      h("label", {}, "Start", h("input", { name: "start", type: "date", required: true })),
      h("label", {}, "End", h("input", { name: "end", type: "date", required: true })),
      h("button", { type: "submit", class: "lab-chip" }, "Run walk-forward"));
    const list = hist.error ? failed(hist) : table([
      { key: "symbol", label: "Symbol" }, { key: "source", label: "Data source" },
      { key: "result", label: "Result", render: (r) => badge(r.result.replaceAll("_", " "), r.result === "SHADOW_ELIGIBLE_FOR_REVIEW" ? "info" : "warn") },
      { key: "net", label: "Holdout net", num: true, render: (r) => fmtPct(r.challenger?.net_return_pct) },
      { key: "dd", label: "Drawdown", num: true, render: (r) => `${fmtNum(r.challenger?.drawdown_pct)}%` },
      { key: "trades", label: "Trades", num: true, render: (r) => r.challenger?.trades ?? "—" },
      { key: "reasons", label: "Deciding checks", render: (r) => r.reasons?.join(". ") || "Passed configured shadow checks" }],
      hist.data, { empty: "No walk-forward evaluations yet." });
    return h("div", { class: "lab-stack" },
      h("p", { class: "lab-banner", role: "note" }, badge("SIMULATION", "warn"), " Backtests replay historical bars and are not paper trading results. They are never mixed into Performance."),
      panel("Run a walk-forward study", [f, out]), panel("Past evaluations", list));
  },

  async stress() {
    const out = h("div", { class: "lab-result" });
    const pct = h("input", { name: "custom_pct", type: "number", step: "0.01", min: "-100", max: "100", value: "-7" });
    const sector = h("input", { name: "sector", placeholder: "Sector name" });
    const pick = h("select", { name: "scenario", onchange: () => { pct.parentElement.hidden = !["sector_drop", "custom"].includes(pick.value); sector.parentElement.hidden = pick.value !== "sector_drop"; } },
      [["nifty_drop_5", "Market -5%"], ["nifty_drop_10", "Market -10%"], ["nifty_drop_20", "Market -20%"], ["sector_drop", "Sector drop"], ["custom", "Custom %"]].map(([v, l]) => h("option", { value: v }, l)));
    const f = h("form", { class: "lab-form", onsubmit: async (e) => {
      e.preventDefault();
      const s = pick.value;
      const payload = { scenario: s, ...(s === "sector_drop" ? { sector: sector.value, custom_pct: pct.value } : s === "custom" ? { custom_pct: pct.value } : {}) };
      out.replaceChildren(stateMsg("loading", "Calculating..."));
      const r = await post("portfolio/stress-test", payload);
      if (r.error) return out.replaceChildren(failed(r));
      const d = r.data;
      out.replaceChildren(h("div", { class: "ws-metrics" }, metric("Current equity", rupees(d.current_equity)), metric("Stressed equity", rupees(d.stressed_equity)),
        metric("Change", d.equity_loss == null ? "—" : rupees(-d.equity_loss), "neg")),
        table([{ key: "symbol", label: "Instrument" }, { key: "sector", label: "Sector" }, { label: "Current", num: true, render: (x) => rupees(x.current_value) },
          { label: "Stressed", num: true, render: (x) => rupees(x.stressed_value) }, { label: "Loss", num: true, render: (x) => rupees(x.loss) }], d.positions, { empty: "No open paper positions to stress." }),
        note([d.assumptions, ...(d.data_warnings || [])].join(" ")));
    } },
      h("label", {}, "Scenario", pick), h("label", { hidden: true }, "Percent", pct), h("label", { hidden: true }, "Sector", sector),
      h("button", { type: "submit", class: "lab-chip" }, "Run stress test"));
    return panel("Portfolio stress test (illustrative, beta 1, paper positions)", [f, out]);
  },

  async sessions() {
    const r = await safeRead("sessions");
    if (r.error) return failed(r);
    const info = (x) => { try { return JSON.parse(x.summary || "null"); } catch { return null; } };
    return panel("Session history", table([
      { key: "trading_day", label: "Day" }, { key: "state", label: "State", render: (x) => badge(x.state) },
      { key: "started", label: "Started", render: (x) => fmtTime(x.started) }, { key: "ended", label: "Ended", render: (x) => fmtTime(x.ended) },
      { label: "Fills", num: true, render: (x) => info(x)?.fills ?? "—" },
      { label: "Realized", num: true, render: (x) => rupees(info(x)?.realized_paise) },
      { label: "AI calls", num: true, render: (x) => info(x)?.ai_calls ?? "—" }], r.data.recent, { empty: "No sessions recorded yet." }));
  },
};
