import { h, panel, table, metric, badge, stateMsg, tabs, subview, onView, safeRead, selectSymbol, fmtNum, fmtPct, fmtTime } from "/assets/ws/ui.js";
import { NexusStore } from "/assets/nexus-store.js";
import { mountGatePanel } from "/assets/ws/gate-panel.js";
import { mountScenarios } from "/assets/ws/forecast.js";
import { symbolNews } from "/assets/ws/news-ui.js";

const VIEWS = [["overview", "Overview"], ["financials", "Financials"], ["technicals", "Technicals"], ["corporate", "Corporate"], ["news", "News"],
  ["peers", "Peers"], ["scenarios", "Scenarios"], ["runs", "Runs"]];
const PROV = { V: "Verified data", C: "Computed by NEXUS", AI: "AI generated", "–": "Missing" };
const SYMBOL = /^[A-Z0-9:&._-]{1,54}$/;

// Provenance tag: V verified, C computed, AI generated, – missing.
export const prov = (code) => h("abbr", { class: `rt-prov rt-prov-${code === "–" ? "miss" : code.toLowerCase()}`, title: PROV[code] }, code);
const fig = (value, code, text) => h("span", { class: "rt-fig" }, value == null ? "—" : text ?? String(value), prov(value == null ? "–" : code));
const unavailable = (what, reason) => stateMsg("unavailable", `${what} unavailable: ${reason}`);
const list = (items, empty) => items?.length ? h("ul", { class: "rt-list" }, items.map(i => h("li", {}, i.text, " ", prov(i.provenance)))) : stateMsg("empty", empty);

let symbol = NexusStore.get("symbol") || "";
let analysisBox;
const status = h("span", { class: "rt-status", role: "status" }); // survives re-renders so the run message stays

function header(root) {
  const input = h("input", { type: "text", id: "rt-symbol", "aria-label": "Symbol", placeholder: "Symbol, e.g. INFY", value: symbol, maxlength: 54, autocomplete: "off" });
  const go = () => {
    const next = input.value.trim().toUpperCase();
    if (SYMBOL.test(next)) selectSymbol(next);
    else status.textContent = "Enter an exchange symbol (letters, digits, : & . _ -).";
  };
  const analyse = async () => {
    if (!symbol) { status.textContent = "Select a symbol first."; return; }
    status.textContent = "Starting research run...";
    try {
      const response = await fetch("/api/research/sessions", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode: "individual", symbols: [symbol] }) });
      const body = await response.json();
      if (!response.ok) throw new Error(typeof body.detail === "string" ? body.detail : "The research run was rejected.");
      status.textContent = `Research run ${body.research_id} started for ${symbol}.`;
      if (subview("overview") === "runs") render(root, true);
    } catch (error) { status.textContent = `Could not start research: ${error.message}`; }
  };
  return h("form", { class: "rt-bar", onsubmit: (e) => { e.preventDefault(); go(); } },
    h("label", { for: "rt-symbol" }, "Instrument"), input,
    h("button", { type: "submit" }, "Load"),
    h("button", { type: "button", class: "primary", id: "rt-analyse", onclick: analyse }, "Analyse"),
    h("button", { type: "button", id: "rt-buddy", onclick: () => window.dispatchEvent(new CustomEvent("nexus:buddy-open", { detail: { symbol } })) }, "Ask Buddy"),
    status);
}

async function overview(body) {
  // Same pattern the backend enforces; a raw instrument key (NSE_EQ|INE...) is not an exchange symbol, so do not send a request that is certain to 422.
  if (!/^[A-Z0-9:&._-]{1,54}$/.test(symbol)) return body.replaceChildren(stateMsg("unavailable", `Analysis needs an exchange symbol; "${symbol}" is an instrument key. Pick the symbol from the instrument search.`));
  const { data, error } = await safeRead(`buddy-analysis/${encodeURIComponent(symbol)}`, { refresh: true });
  if (error) return body.replaceChildren(stateMsg("error", error));
  const { price, gate, trend } = data;
  const gateBox = h("div", { id: "rt-gate" });
  body.replaceChildren(
    h("div", { class: "rt-metrics" },
      metric("Last", price.state === "ok" ? fig(price.value, "V", fmtNum(price.value)) : unavailable("Price", price.reason)),
      metric("Day change", price.state === "ok" ? fig(price.change_pct, "V", fmtPct(price.change_pct)) : "—"),
      metric("Source", price.state === "ok" ? price.source : "—"),
      metric("Investor gate", gate.state === "ok" ? h("span", {}, badge(gate.verdict, gate.verdict === "PASS" ? "pos" : "neg"), prov("C")) : unavailable("Gate", gate.reason)),
      metric("Trend", trend.state === "ok" ? h("span", {}, trend.overall, prov("C")) : unavailable("Trend", trend.reason))),
    h("div", { class: "ws-grid" },
      panel("Reasons to buy", list(data.reasons_to_buy, "No supporting signals from the available data.")),
      panel("Reasons to avoid", list(data.reasons_to_avoid, "No blocking signals from the available data.")),
      panel("Entry conditions", list(data.entry_conditions, "None computed.")),
      panel("Downside risks", list(data.downside_risks, "None computed.")),
      panel("Investor gate", gateBox)));
  await mountGatePanel(gateBox, symbol);
}

async function financials(body) {
  // The statements route needs an ISIN. buddy-analysis resolves it without a failing request; only call the route when it did.
  const pre = await safeRead(`buddy-analysis/${encodeURIComponent(symbol)}`);
  if (pre.error) return body.replaceChildren(unavailable("Financial statements", pre.error));
  if (pre.data.financials?.state !== "ok") return body.replaceChildren(unavailable("Financial statements", pre.data.financials?.reason || "no ISIN or statements for this instrument"));
  const { data, error } = await safeRead(`investment/financials/${encodeURIComponent(symbol)}`);
  if (error) return body.replaceChildren(unavailable("Financial statements", error));
  const cell = (key, d = 2) => (r) => fig(r[key], "V", fmtNum(r[key], d));
  body.replaceChildren(
    table([{ key: "period_ending", label: "Period" }, { key: "revenue_cr", label: "Revenue (Cr)", num: true, render: cell("revenue_cr") },
      { key: "net_profit_cr", label: "Net profit (Cr)", num: true, render: cell("net_profit_cr") },
      { key: "operating_margin_pct", label: "Op. margin %", num: true, render: (r) => fig(r.operating_margin_pct, "C", fmtNum(r.operating_margin_pct, 1)) },
      { key: "revenue_yoy_pct", label: "Revenue YoY", num: true, render: (r) => fig(r.revenue_yoy_pct, "C", fmtPct(r.revenue_yoy_pct, 1)) },
      { key: "diluted_eps", label: "Diluted EPS", num: true, render: cell("diluted_eps") }],
      data.rows, { empty: "The data provider returned no statements: " + Object.entries(data.sources).map(([k, v]) => `${k} ${v.status}`).join("; ") }),
    h("p", { class: "rt-note" }, data.limitations));
}

async function technicals(body) {
  const { data, error } = await safeRead(`scanner/trend-alignment?symbol=${encodeURIComponent(symbol)}`);
  if (error) return body.replaceChildren(unavailable("Trend alignment", error));
  const row = (name, v) => ({ name, state: v.state, detail: v.slope_pct ?? v.required ?? "" });
  body.replaceChildren(
    h("div", { class: "rt-metrics" }, metric("Overall", h("span", {}, data.overall, prov("C"))),
      metric("RSI 14 (daily)", fig(data.stock.rsi_14_daily, "C", fmtNum(data.stock.rsi_14_daily, 1)))),
    table([{ key: "name", label: "Timeframe" }, { key: "state", label: "State", render: (r) => h("span", {}, r.state, prov(r.state === "INSUFFICIENT_DATA" ? "–" : "C")) }],
      ["weekly", "daily", "hourly"].map(k => row(k, data.stock[k]))),
    ...(data.data_warnings || []).map(w => h("p", { class: "rt-note" }, w)));
}

async function corporate(body) {
  const { data, error } = await safeRead(`intelligence/events?symbol=${encodeURIComponent(symbol)}`);
  if (error) return body.replaceChildren(unavailable("Corporate intelligence", error));
  body.replaceChildren(table([{ key: "published_at", label: "Published", render: (r) => fmtTime(r.published_at) }, { key: "category", label: "Category" },
    { key: "title", label: "Event", render: (r) => h("span", {}, r.title, prov("V")) }, { key: "materiality", label: "Materiality", num: true }],
    data, { empty: `No corporate intelligence events on file for ${symbol}. Absence of events is not evidence of safety.` }));
}

async function peers(body) {
  const { data, error } = await safeRead("scanner");
  if (error) return body.replaceChildren(unavailable("Peer list", error));
  const me = data.find(r => r.symbol === symbol);
  if (!me?.sector) return body.replaceChildren(unavailable("Peers", `no sector classification for ${symbol}`));
  const rows = data.filter(r => r.sector === me.sector);
  body.replaceChildren(h("p", { class: "rt-note" }, `Sector: ${me.sector}`),
    table([{ key: "symbol", label: "Symbol", render: (r) => h("button", { type: "button", class: "rt-link", onclick: () => selectSymbol(r.symbol) }, r.symbol) },
      { key: "price", label: "Price", num: true, render: (r) => fig(r.price, "V", fmtNum(r.price)) },
      { key: "change_pct", label: "Change", num: true, render: (r) => fig(r.change_pct, "V", fmtPct(r.change_pct)) }], rows));
}

async function runs(body) {
  const { data, error } = await safeRead("research/sessions", { refresh: true });
  if (error) return body.replaceChildren(unavailable("Research runs", error));
  const mine = (data.history || []).filter(r => r.symbol === symbol);
  body.replaceChildren(table([{ key: "id", label: "Run" }, { key: "state", label: "State", render: (r) => badge(r.state) }, { key: "mode", label: "Mode" },
    { key: "created", label: "Started", render: (r) => fmtTime(r.created) }], mine, { empty: `No research runs for ${symbol} yet. Use Analyse to start one.` }));
}

const RENDERERS = { overview, financials, technicals, corporate, peers, runs,
  news: async (body) => body.replaceChildren(await symbolNews(symbol)),
  scenarios: (body) => mountScenarios(body, symbol) };

let last = { key: "", at: 0 };
async function render(root, force = false) {
  const current = subview("overview");
  // the shell fires both nexus:view and hashchange for one navigation: render once
  const key = `${symbol}|${current}`;
  if (!force && key === last.key && Date.now() - last.at < 600) return;
  last = { key, at: Date.now() };
  analysisBox = h("div", { class: "rt-view" }, stateMsg("loading", "Loading..."));
  const body = analysisBox;
  root.replaceChildren(header(root), tabs("research-terminal", VIEWS, current));
  if (!symbol) return root.append(stateMsg("empty", "Select an instrument to open its research terminal."));
  root.append(panel(`${symbol} · ${VIEWS.find(v => v[0] === current)?.[1] ?? current}`, body),
    h("p", { class: "rt-legend" }, "Provenance: ", Object.entries(PROV).map(([k, v]) => h("span", {}, prov(k), ` ${v} `))));
  try { await (RENDERERS[current] ?? overview)(body); } catch (error) { if (body === analysisBox) body.replaceChildren(stateMsg("error", error.message)); }
}

const follow = (next) => {
  next = String(next || "").toUpperCase();
  if (!next || next === symbol) return;
  symbol = next;
  if (document.documentElement.dataset.nexusWorkspace === "research-terminal") render(document.getElementById("ws-research-terminal"));
};
window.addEventListener("nexus:instrument", ({ detail }) => follow(detail));
NexusStore.subscribe("symbol", follow);
onView("research-terminal", (root) => { symbol = NexusStore.get("symbol") || symbol; return render(root); });
