import { h, panel, table, metric, badge, stateMsg, safeRead, fmtNum, fmtMoney, fmtPct } from "/assets/ws/ui.js";

const HORIZONS = ["5D", "1M", "3M", "6M", "1Y"];
const NS = "http://www.w3.org/2000/svg";
const svg = (tag, attrs = {}, ...kids) => {
  const el = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, String(v));
  el.append(...kids.flat().filter(Boolean));
  return el;
};
const text = (x, y, s, attrs = {}) => { const t = svg("text", { x, y, class: "fc-axis", ...attrs }); t.textContent = s; return t; };

// Fan chart: p10..p90 band, p50 line, start-price rule. Numbers come only from the API response.
function fanChart(data) {
  const W = 640, H = 260, L = 56, R = 12, T = 12, B = 28, fan = data.fan;
  const lo = Math.min(...fan.map(p => p.p10)), hi = Math.max(...fan.map(p => p.p90));
  const pad = (hi - lo) * 0.05 || 1, min = lo - pad, max = hi + pad, last = fan[fan.length - 1].t;
  const x = t => L + (t / last) * (W - L - R), y = v => T + (1 - (v - min) / (max - min)) * (H - T - B);
  const line = key => fan.map((p, i) => `${i ? "L" : "M"}${x(p.t).toFixed(1)},${y(p[key]).toFixed(1)}`).join("");
  const band = `${line("p90")}${[...fan].reverse().map(p => `L${x(p.t).toFixed(1)},${y(p.p10).toFixed(1)}`).join("")}Z`;
  const ticks = [min + pad, (min + max) / 2, max - pad];
  return svg("svg", { viewBox: `0 0 ${W} ${H}`, class: "fc-svg", role: "img", "aria-label": `Bear, base and bull price scenarios for ${data.symbol} over ${data.horizon}` },
    ticks.map(v => svg("g", {}, svg("line", { x1: L, x2: W - R, y1: y(v), y2: y(v), class: "fc-grid" }), text(L - 6, y(v) + 4, fmtNum(v, 0), { "text-anchor": "end" }))),
    svg("path", { d: band, class: "fc-band" }),
    svg("line", { x1: L, x2: W - R, y1: y(data.last_price), y2: y(data.last_price), class: "fc-start" }),
    svg("path", { d: line("p90"), class: "fc-bull" }), svg("path", { d: line("p10"), class: "fc-bear" }), svg("path", { d: line("p50"), class: "fc-base" }),
    text(L, H - 8, fan[0].date), text(W - R, H - 8, fan[fan.length - 1].date, { "text-anchor": "end" }),
    text(W - R - 4, y(fan[fan.length - 1].p90) - 5, "bull p90", { "text-anchor": "end", class: "fc-axis fc-bull-t" }),
    text(W - R - 4, y(fan[fan.length - 1].p10) + 13, "bear p10", { "text-anchor": "end", class: "fc-axis fc-bear-t" }));
}

// Volatility cone: realised annualised vol per window (min..max, p25..p75, median tick, current dot).
function coneChart(cone) {
  const W = 640, H = 220, L = 44, R = 12, T = 12, B = 28;
  const max = Math.max(...cone.map(c => c.max)) * 1.05, y = v => T + (1 - v / max) * (H - T - B);
  const step = (W - L - R) / cone.length, cx = i => L + step * (i + 0.5);
  return svg("svg", { viewBox: `0 0 ${W} ${H}`, class: "fc-svg", role: "img", "aria-label": "Realised volatility cone by window length" },
    [0, max / 2, max].map(v => svg("g", {}, svg("line", { x1: L, x2: W - R, y1: y(v), y2: y(v), class: "fc-grid" }), text(L - 6, y(v) + 4, `${v.toFixed(0)}%`, { "text-anchor": "end" }))),
    cone.map((c, i) => svg("g", {},
      svg("line", { x1: cx(i), x2: cx(i), y1: y(c.max), y2: y(c.min), class: "fc-whisker" }),
      svg("rect", { x: cx(i) - 9, y: y(c.p75), width: 18, height: Math.max(1, y(c.p25) - y(c.p75)), class: "fc-iqr" }),
      svg("line", { x1: cx(i) - 12, x2: cx(i) + 12, y1: y(c.median), y2: y(c.median), class: "fc-median" }),
      svg("circle", { cx: cx(i), cy: y(c.current), r: 4, class: "fc-current" }),
      text(cx(i), H - 8, `${c.window_days}d`, { "text-anchor": "middle" }))));
}

function simulator(data, state) {
  const out = h("div", { class: "fc-sim-out" });
  const amount = h("input", { id: "fc-amount", type: "number", min: "1", step: "1000", value: state.amount, inputmode: "decimal" });
  const draw = () => {
    state.amount = +amount.value;
    if (!(state.amount > 0)) return out.replaceChildren(stateMsg("empty", "Enter an amount above zero."));
    const rows = ["bear", "base", "bull"].map(k => {
      const value = state.amount * data.scenarios[k].price / data.last_price;
      return { k, p: data.scenarios[k].p, value, pl: value - state.amount, pct: (value / state.amount - 1) * 100 };
    });
    out.replaceChildren(table([
      { key: "k", label: "Scenario", render: r => `${r.k} (p${r.p})` },
      { key: "value", label: `Value after ${data.horizon}`, num: true, render: r => fmtMoney(r.value) },
      { key: "pl", label: "Profit / loss", num: true, render: r => h("span", { class: r.pl < 0 ? "fc-loss" : "fc-gain" }, `${r.pl >= 0 ? "+" : "-"}${fmtMoney(Math.abs(r.pl))}`) },
      { key: "pct", label: "Return", num: true, render: r => fmtPct(r.pct) }], rows, { caption: "Hypothetical outcomes" }),
      h("p", { class: "fc-note" }, `In ${data.prob_below_start_pct}% of simulated paths the value ended below the amount invested. Costs, taxes and dividends are not included.`));
  };
  amount.addEventListener("input", draw);
  draw();
  return panel("Investment simulator (hypothetical)", [
    h("p", { class: "fc-note" }, "Hypothetical only: no order is placed and nothing here is a recommendation. Ranges come from the same simulated distribution as the chart."),
    h("div", { class: "fc-row" }, h("label", { for: "fc-amount" }, "Amount (₹)"), amount, h("span", { class: "fc-dim" }, `Horizon: ${data.horizon} (set above)`)), out]);
}

function walkForward(data) {
  const wf = data.walk_forward;
  if (wf.status !== "ok") return panel("Walk-forward check", stateMsg("unavailable", wf.reason));
  const names = { naive: "Naive (price stays)", drift: "Drift", ewma: "EWMA volatility", bootstrap: "Bootstrap Monte Carlo" };
  const rows = Object.entries(wf.methods).map(([k, v]) => ({ name: names[k], ...v }));
  return panel("Walk-forward check: how reliable has each method been?", [
    table([{ key: "name", label: "Method" },
      { key: "interval_coverage_pct", label: "80% band coverage", num: true, render: r => `${r.interval_coverage_pct}%` },
      { key: "mae_vs_naive", label: "Median error vs naive", num: true, render: r => (Number.isFinite(r.mae_vs_naive) ? `${r.mae_vs_naive}x` : "unavailable") },
      { key: "mean_interval_width_pct", label: "Avg band width", num: true, render: r => `${r.mean_interval_width_pct}%` }], rows, { caption: "Walk-forward results" }),
    h("p", { class: "fc-note" }, `${wf.n_origins} test origins on this symbol's own history. Coverage near 80% means the band was honest; far below means it was too narrow. Error vs naive below 1.0x means it beat "price stays the same" on this history only.`),
    h("ul", { class: "fc-notes" }, wf.notes.map(n => h("li", {}, n)))]);
}

function render(container, data, state, reload) {
  const picker = h("div", { class: "fc-row", role: "group", "aria-label": "Horizon" },
    HORIZONS.map(code => h("button", { type: "button", class: "fc-h", "aria-pressed": code === data.horizon ? "true" : "false", onclick: () => reload(code) }, code)));
  const label = h("div", { class: "fc-label", role: "note" }, badge("Statistical scenario", "warn"), " ", data.label);
  const head = [picker, label];
  if (data.status !== "ok") {
    const kind = data.status === "refused" ? "empty" : "unavailable";
    return container.replaceChildren(h("div", { class: "fc ws" }, head,
      stateMsg(kind, data.status === "refused" ? `Scenarios refused: ${data.reason}` : data.reason)));
  }
  const s = data.scenarios;
  container.replaceChildren(h("div", { class: "fc ws" }, head,
    h("div", { class: "ws-metrics" }, metric("Last close", fmtMoney(data.last_price)),
      metric(`Bear p10 · ${data.horizon}`, fmtMoney(s.bear.price), "neg"), metric("Base p50", fmtMoney(s.base.price)), metric("Bull p90", fmtMoney(s.bull.price), "pos"),
      metric("History used", `${data.n_observations} days`)),
    h("p", { class: "fc-note" }, `Data window ${data.data_window.start} to ${data.data_window.end}. Method: bootstrap Monte Carlo of daily log returns (${data.methods.bootstrap.n_observations} observations, fixed seed ${data.seed}).`),
    panel(`Scenario fan: ${data.horizon}`, fanChart(data)),
    h("div", { class: "ws-grid" }, simulator(data, state), panel("Volatility cone (annualised realised vol)", [coneChart(data.volatility_cone),
      h("p", { class: "fc-note" }, "Bars span min to max of past rolling volatility, boxes the middle half, the dash the median, the dot today's reading.")])),
    walkForward(data),
    panel("Method notes", [
      table([{ key: "method", label: "Method" }, { key: "p10", label: "p10", num: true, render: r => fmtMoney(r.p10) }, { key: "p50", label: "p50", num: true, render: r => fmtMoney(r.p50) },
        { key: "p90", label: "p90", num: true, render: r => fmtMoney(r.p90) }, { key: "note", label: "Assumption", render: r => r.assumptions?.[0] }], Object.values(data.methods), { caption: "Methods" }),
      h("ul", { class: "fc-notes" }, data.assumptions.map(a => h("li", {}, a)))])));
}

// Contract used by research-terminal and buddy-drawer: mountScenarios(container, symbol) -> Promise<void>.
export async function mountScenarios(container, symbol) {
  if (!symbol) return container.replaceChildren(stateMsg("empty", "Select an instrument to see statistical scenarios."));
  const state = { amount: 100000 };
  const load = async horizon => {
    container.replaceChildren(stateMsg("loading", `Computing ${horizon} scenarios for ${symbol}...`));
    const { data, error } = await safeRead(`forecast/${encodeURIComponent(symbol)}?horizon=${horizon}`);
    if (error) return container.replaceChildren(stateMsg("error", `Scenarios failed: ${error}`));
    render(container, data, state, load);
  };
  await load("3M");
}
