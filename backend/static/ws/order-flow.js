import { h, panel, table, metric, badge, stateMsg, tabs, subview, onView, poll, selectSymbol, fmtNum, fmtPct, fmtTime, fmtUpdated, updatedTag, tone } from "/assets/ws/ui.js";

const VIEWS = [
  ["flow", "Market Flow"],
  ["blocks", "Order Blocks"],
  ["profile", "Volume Profile"],
  ["edge", "Edge Analytics"],
];
const MODES = [
  ["best_setup", "Best Complete Setup"],
  ["strongest_flow", "Strongest Order Flow"],
  ["momentum_flow", "Momentum + Flow"],
];
const OB_STATUS_KIND = { IN_ZONE: "pos", RETESTED_HELD: "info", UNTESTED: "warn", MITIGATED: "neg" };
const VERDICT_KIND = {
  POSITIVE_OOS_CANDIDATE: "pos",
  BEATS_CONTROL_BELOW_COSTS: "warn",
  NO_EDGE_AFTER_COSTS: "neg",
  INSUFFICIENT_EVIDENCE: "info",
};

const st = {
  mode: "best_setup",
  interval: "5m",
  symbol: "INFY",
  showExcluded: false,
  lastFlow: null,
  lastBt: null,
};
let root, shell = null, current = "flow";

const api = async (path, opts) => {
  const r = await fetch(`/api/order-flow/${path}`, { cache: "no-store", ...opts });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(typeof j.detail === "string" ? j.detail : `Request failed (${r.status})`);
  return j;
};

const meter = (val, kind = "info") => {
  const pct = Math.max(0, Math.min(100, Number(val) || 0));
  return h("span", { class: "of-meter-wrap" },
    h("span", {}, val == null ? "—" : fmtNum(val, 1)),
    h("i", { class: "of-meter", "aria-hidden": "true" }, h("b", { class: kind, style: `width:${pct.toFixed(0)}%` })));
};

const openTicket = (sym) => {
  selectSymbol(sym);
  window.dispatchEvent(new CustomEvent("nexus:trade-ticket", { detail: { symbol: sym } }));
  location.hash = "#guardian";
};
const openProfile = (sym) => { st.symbol = sym; location.hash = "#order-flow/profile"; };
const openBlocks = (sym) => { st.symbol = sym; location.hash = "#order-flow/blocks"; };

const srcKind = (s) => (s === "LIVE" || s === "LIVE_TAPE" ? "pos" : s === "SIMULATED" ? "info" : s === "UNAVAILABLE" ? "neg" : "warn");

function buildShell() {
  shell = { tabs: h("div"), body: h("div"), updated: updatedTag(Date.now(), { label: "Updated", testid: "order-flow-last-updated", style: "margin-left:auto" }) };
  root.replaceChildren(
    h("header", { class: "of-head" },
      h("h1", {}, "Order Flow Intelligence"),
      badge("PAPER MODE", "info"),
      badge("REAL BROKER ORDER: LOCKED", "warn"),
      badge("NSE F&O Focus", ""),
      shell.updated),
    h("div", { class: "of-disclaimer", role: "note" },
      badge("MANUAL REVIEW ONLY", "warn"),
      "Order-flow and order-block rankings are preliminary research signals — never BUY ELIGIBLE and never auto-execute trades. 5-specialist consensus and Risk Guardian remain mandatory."),
    shell.tabs,
    shell.body);
}

// ---- A. Market Flow ----------------------------------------------------------------------------
function flowTable(rows, sideLabel, emptyMsg) {
  const kind = sideLabel === "BULL" ? "pos" : "neg";
  return table([
    { key: "symbol", label: "Symbol", render: (r) => h("button", { type: "button", class: "of-link", onclick: () => openProfile(r.symbol) }, r.symbol) },
    { key: "confluence", label: "Conf", render: (r) => badge(r.confluence || "0/0", r.agree >= 4 ? kind : "") },
    { key: "flow_strength", label: "Flow", num: true, render: (r) => meter(r.flow_strength, kind) },
    { key: "setup_score", label: "Setup", num: true, render: (r) => r.setup_score == null ? "—" : fmtNum(r.setup_score, 1) },
    { key: "buy_pct", label: "Buy%", num: true, render: (r) => r.buy_pct == null ? "—" : h("span", {}, `${fmtNum(r.buy_pct, 1)}%`, h("small", { class: "of-muted", style: "display:block" }, r.buy_pct_source)) },
    { key: "rupee_flow_cr", label: "CVD ₹Cr", num: true, render: (r) => r.rupee_flow_cr == null ? "—" : h("span", { class: tone(r.rupee_flow_cr) === "pos" ? "of-pos" : tone(r.rupee_flow_cr) === "neg" ? "of-neg" : "" }, `${r.rupee_flow_cr > 0 ? "+" : ""}${fmtNum(r.rupee_flow_cr, 2)}`) },
    { key: "vwap", label: "VWAP / POC", render: (r) => h("span", { class: "of-muted" }, `${r.vwap ?? "—"} / ${r.poc ?? "—"}`) },
    { key: "ob", label: "Order Block", render: (r) => r.best_ob ? badge(`${r.best_ob.side} ${r.best_ob.status}`, OB_STATUS_KIND[r.best_ob.status] || "") : "—" },
    { key: "src", label: "Source", render: (r) => h("span", {}, badge(r.data_source || "UNAVAILABLE", srcKind(r.data_source)), h("small", { class: "of-muted", style: "display:block" }, r.as_of ? fmtTime(r.as_of) : "—")) },
    { key: "act", label: "Actions", render: (r) => h("span", { class: "of-acts" },
      h("button", { type: "button", class: "of-link", onclick: () => openBlocks(r.symbol) }, "Blocks"),
      h("button", { type: "button", class: "of-link", onclick: () => openTicket(r.symbol) }, "Ticket")) },
  ], rows.slice(0, 20), { empty: emptyMsg, caption: `${sideLabel} order flow setups` });
}

async function renderFlow(force = false) {
  const path = force
    ? `refresh?mode=${encodeURIComponent(st.mode)}&interval=${encodeURIComponent(st.interval)}`
    : `market-flow?mode=${encodeURIComponent(st.mode)}&interval=${encodeURIComponent(st.interval)}`;
  const [data, alertsData] = await Promise.all([
    api(path, force ? { method: "POST" } : undefined),
    api("alerts?limit=25").catch(() => ({ alerts: [] })),
  ]);
  st.lastFlow = data;

  const modeBar = h("div", { class: "of-pills", role: "group", "aria-label": "Ranking mode" },
    MODES.map(([id, label]) => h("button", {
      type: "button",
      class: `of-btn ${st.mode === id ? "active" : ""}`,
      "aria-pressed": String(st.mode === id),
      onclick: () => { st.mode = id; loadView(); },
    }, label)));

  const ivSel = h("select", { "aria-label": "Timeframe", onchange: (e) => { st.interval = e.target.value; loadView(); } },
    ["5m", "15m", "1h", "1d"].map((iv) => h("option", { value: iv, selected: st.interval === iv }, iv)));

  const refreshBtn = h("button", { type: "button", class: "of-btn primary", onclick: async () => { refreshBtn.disabled = true; try { await renderFlow(true); } finally { refreshBtn.disabled = false; } } }, "Scan Now");

  const alerts = alertsData.alerts || [];
  const alertsEl = alerts.length
    ? h("ul", { class: "of-alerts" }, alerts.slice(0, 12).map((a) => h("li", { class: `of-alert ${a.side === "BULL" ? "bull" : a.side === "BEAR" ? "bear" : ""} ${a.acknowledged ? "acked" : ""}` },
        h("div", { class: "of-alert-head" },
          badge(`P${a.priority}`, a.priority === 1 ? "neg" : a.priority === 2 ? "warn" : ""),
          h("strong", {}, `${a.symbol} (${a.exchange})`),
          badge(a.alert_type.replaceAll("_", " "), a.side === "BULL" ? "pos" : a.side === "BEAR" ? "neg" : "info"),
          badge(a.data_source, srcKind(a.data_source)),
          h("span", { class: "of-muted" }, fmtTime(a.ts)),
          a.acknowledged ? badge("ACKED", "") : h("button", { type: "button", class: "of-btn", style: "margin-inline-start:auto;min-height:22px;padding:0 8px", onclick: async () => {
            await api(`alerts/${encodeURIComponent(a.id)}/ack`, { method: "POST" });
            renderFlow(false);
          } }, "Ack")),
        h("div", {}, a.reason),
        h("div", { class: "of-muted" }, `Price: ${a.price != null ? fmtNum(a.price) : "—"} · Stop ref: ${a.stop_reference != null ? fmtNum(a.stop_reference) : "—"} · Invalidation: ${a.invalidation_conditions}`))))
    : stateMsg("empty", "No smart alerts triggered yet. Alerts fire automatically on flow confluence, OB retests, VWAP/POC shifts, and CVD divergences.");

  const c = data.counts || {};
  shell.body.replaceChildren(h("div", { class: "of-stack" },
    h("div", { class: "of-toolbar" }, modeBar, ivSel, refreshBtn, badge(`Feed: ${data.quote_overall || "—"}`, srcKind(data.quote_overall))),
    h("div", { class: "ws-metrics" },
      metric("F&O Universe", String(data.universe_size ?? 0)),
      metric("Eligible", String(c.eligible ?? 0)),
      metric("Bullish", String(c.bullish ?? 0), "pos"),
      metric("Bearish", String(c.bearish ?? 0), "neg"),
      metric("Neutral", String(c.neutral ?? 0)),
      metric("Excluded (gates)", String(c.excluded ?? 0))),
    h("div", { class: "of-split" },
      panel("Top Bullish Flow Setups", flowTable(data.bullish || [], "BULL", "No bullish setups passed gates.")),
      panel("Top Bearish Flow Setups", flowTable(data.bearish || [], "BEAR", "No bearish setups passed gates."))),
    panel(`Smart Alerts (${alerts.filter((a) => !a.acknowledged).length} unread)`, alertsEl)));
}

// ---- B. Order Blocks + Candlestick SVG ---------------------------------------------------------
function buildCandleObSvg(bars, blocks, vwap) {
  if (!bars?.length) return stateMsg("empty", "No closed candle bars available to chart.");
  const NS = "http://www.w3.org/2000/svg";
  const el = (t, a = {}) => { const n = document.createElementNS(NS, t); for (const [k, v] of Object.entries(a)) if (v != null) n.setAttribute(k, String(v)); return n; };
  const W = 860, H = 290, PL = 12, PR = 62, PT = 14, PB = 24;
  const shown = bars.slice(-60);
  const lows = shown.map((b) => Number(b.low));
  const highs = shown.map((b) => Number(b.high));
  for (const z of blocks.slice(0, 6)) { lows.push(Number(z.zone_low)); highs.push(Number(z.zone_high)); }
  if (vwap) { lows.push(vwap); highs.push(vwap); }
  const lo = Math.min(...lows), hi = Math.max(...highs), span = Math.max(0.01, hi - lo);
  const y = (p) => PT + (1 - (p - lo) / span) * (H - PT - PB);
  const xStep = (W - PL - PR) / Math.max(1, shown.length);
  const cw = Math.max(2, Math.min(10, xStep * 0.65));

  const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, class: "of-svg", role: "img", "aria-label": "Candlestick chart with Order Block zones and VWAP" });
  // Grid
  for (let i = 0; i <= 4; i++) {
    const p = lo + (span * i) / 4;
    const yy = y(p);
    svg.append(el("line", { x1: PL, x2: W - PR, y1: yy, y2: yy, stroke: "var(--chart-grid)", "stroke-width": 1 }));
    const txt = el("text", { x: W - PR + 4, y: yy + 4, fill: "var(--muted)", "font-size": 10 });
    txt.textContent = p.toFixed(1);
    svg.append(txt);
  }
  // OB zones
  for (const z of blocks.slice(0, 6)) {
    const fill = z.side === "BULL" ? "var(--pos-tint)" : "var(--neg-tint)";
    const stroke = z.side === "BULL" ? "var(--pos)" : "var(--neg)";
    const y1 = y(z.zone_high), y2 = y(z.zone_low);
    svg.append(el("rect", { x: PL, y: y1, width: W - PL - PR, height: Math.max(2, y2 - y1), fill, stroke, "stroke-width": 1, "stroke-dasharray": z.status === "UNTESTED" ? "4 3" : null }));
  }
  // VWAP line
  if (vwap) {
    const vy = y(vwap);
    svg.append(el("line", { x1: PL, x2: W - PR, y1: vy, y2: vy, stroke: "var(--chart-vwap)", "stroke-width": 1.5, "stroke-dasharray": "5 3" }));
  }
  // Candles
  shown.forEach((b, i) => {
    const cx = PL + (i + 0.5) * xStep;
    const up = Number(b.close) >= Number(b.open);
    const col = up ? "var(--chart-up)" : "var(--chart-down)";
    svg.append(el("line", { x1: cx, x2: cx, y1: y(Number(b.high)), y2: y(Number(b.low)), stroke: col, "stroke-width": 1 }));
    const bt = y(Math.max(Number(b.open), Number(b.close)));
    const bb = y(Math.min(Number(b.open), Number(b.close)));
    svg.append(el("rect", { x: cx - cw / 2, y: bt, width: cw, height: Math.max(1.5, bb - bt), fill: col }));
  });
  return h("div", { class: "of-chart-box" }, svg,
    h("div", { class: "of-legend" },
      h("span", {}, h("i", { style: "background:var(--pos-tint);border:1px solid var(--pos)" }), "Bullish OB"),
      h("span", {}, h("i", { style: "background:var(--neg-tint);border:1px solid var(--neg)" }), "Bearish OB"),
      vwap ? h("span", {}, h("i", { style: "background:var(--chart-vwap)" }), `VWAP ${fmtNum(vwap)}`) : null));
}

async function renderBlocks() {
  const [data, symData] = await Promise.all([
    api(`order-blocks?interval=${encodeURIComponent(st.interval)}`),
    api(`volume-profile/${encodeURIComponent(st.symbol)}?interval=${encodeURIComponent(st.interval)}`),
  ]);
  const symInput = h("input", { type: "text", value: st.symbol, maxlength: 40, placeholder: "Symbol", "aria-label": "Chart symbol" });
  const loadBtn = h("button", { type: "button", class: "of-btn primary", onclick: () => { st.symbol = symInput.value.trim().toUpperCase() || "INFY"; loadView(); } }, "Inspect Chart");
  const toggleBtn = h("button", { type: "button", class: `of-btn ${st.showExcluded ? "active" : ""}`, onclick: () => { st.showExcluded = !st.showExcluded; renderBlocks(); } },
    st.showExcluded ? "Hide Excluded / Mitigated" : `Show Excluded / Mitigated (${data.counts?.excluded ?? 0})`);

  const activeRows = data.active || [];
  const excludedRows = data.excluded || [];

  shell.body.replaceChildren(h("div", { class: "of-stack" },
    h("div", { class: "of-toolbar" }, symInput, loadBtn, toggleBtn, badge(`Active: ${data.counts?.active ?? 0}`, "pos"), badge(`Source: ${symData.bar_source || "—"}`, srcKind(symData.bar_source))),
    panel(`${symData.symbol} — Closed-Candle Order Block Chart (${symData.interval})`,
      buildCandleObSvg(symData.bars || [], symData.order_blocks?.active || [], symData.profile?.vwap)),
    panel("Active Bullish & Bearish Order Blocks", table([
      { key: "symbol", label: "Symbol", render: (r) => h("button", { type: "button", class: "of-link", onclick: () => openBlocks(r.symbol) }, r.symbol) },
      { key: "side", label: "Side", render: (r) => badge(r.side, r.side === "BULL" ? "pos" : "neg") },
      { key: "status", label: "Status", render: (r) => badge(r.status, OB_STATUS_KIND[r.status] || "") },
      { key: "zone", label: "Zone ₹", render: (r) => `${fmtNum(r.zone_low)}–${fmtNum(r.zone_high)}` },
      { key: "distance_pct", label: "Dist%", num: true, render: (r) => `${fmtNum(r.distance_pct, 2)}%` },
      { key: "zone_width_atr", label: "ATR W", num: true, render: (r) => `${fmtNum(r.zone_width_atr, 2)}x` },
      { key: "age_bars", label: "Age", num: true, render: (r) => `${r.age_bars}b` },
      { key: "quality_score", label: "Quality", num: true, render: (r) => meter(r.quality_score, r.quality_score >= 70 ? "pos" : "info") },
      { key: "invalidation_level", label: "Invalidation", num: true, render: (r) => fmtNum(r.invalidation_level) },
      { key: "reference_stop", label: "Ref Stop", num: true, render: (r) => fmtNum(r.reference_stop) },
      { key: "vwap", label: "VWAP", render: (r) => r.vwap_aligned === true ? badge("WITH", "pos") : r.vwap_aligned === false ? badge("AGAINST", "warn") : "—" },
      { key: "rank_reason", label: "Why ranked" },
    ], activeRows, { empty: "No active unmitigated Order Blocks within 1.5% of price." })),
    st.showExcluded ? panel("Excluded / Mitigated Blocks (transparency log)", table([
      { key: "symbol", label: "Symbol" },
      { key: "side", label: "Side", render: (r) => badge(r.side, r.side === "BULL" ? "pos" : "neg") },
      { key: "status", label: "Status", render: (r) => badge(r.status, OB_STATUS_KIND[r.status] || "") },
      { key: "zone", label: "Zone ₹", render: (r) => `${fmtNum(r.zone_low)}–${fmtNum(r.zone_high)}` },
      { key: "exclusion_reason", label: "Exclusion reason" },
    ], excludedRows, { empty: "No excluded blocks." })) : null));
}

// ---- C. Volume Profile -------------------------------------------------------------------------
function buildVapSvg(profile, ltp) {
  const bins = profile?.bins || [];
  if (!bins.length) return stateMsg("empty", "No volume-at-price bins available for this symbol.");
  const NS = "http://www.w3.org/2000/svg";
  const el = (t, a = {}) => { const n = document.createElementNS(NS, t); for (const [k, v] of Object.entries(a)) if (v != null) n.setAttribute(k, String(v)); return n; };
  const W = 820, rowH = 12, PT = 14, PB = 16, PL = 72, PR = 78;
  const shown = [...bins].reverse();
  const H = PT + PB + shown.length * rowH;
  const maxV = Math.max(1, ...shown.map((b) => Number(b.volume)));
  const barMax = W - PL - PR;

  const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, class: "of-svg", role: "img", "aria-label": "Volume-at-Price histogram" });
  shown.forEach((b, i) => {
    const yy = PT + i * rowH;
    const inVA = profile.val != null && profile.vah != null && b.price >= profile.val && b.price <= profile.vah;
    if (inVA) svg.append(el("rect", { x: PL, y: yy, width: barMax, height: rowH, fill: "var(--accent-tint)", opacity: "0.45" }));
    const bw = (Number(b.buy_volume) / maxV) * barMax;
    const sw = (Number(b.sell_volume) / maxV) * barMax;
    const uw = (Number(b.unknown_volume) / maxV) * barMax;
    svg.append(el("rect", { x: PL, y: yy + 1, width: bw, height: rowH - 2, fill: "var(--pos)" }));
    svg.append(el("rect", { x: PL + bw, y: yy + 1, width: sw, height: rowH - 2, fill: "var(--neg)" }));
    svg.append(el("rect", { x: PL + bw + sw, y: yy + 1, width: uw, height: rowH - 2, fill: "var(--control)" }));
    if (profile.poc != null && Math.abs(b.price - profile.poc) < 0.001) {
      svg.append(el("rect", { x: PL, y: yy, width: barMax, height: rowH, fill: "none", stroke: "var(--warn)", "stroke-width": 1.2 }));
    }
    const lbl = el("text", { x: PL - 6, y: yy + 9, "text-anchor": "end", fill: "var(--muted)", "font-size": 9 });
    lbl.textContent = b.price.toFixed(2);
    svg.append(lbl);
    const vLbl = el("text", { x: W - PR + 6, y: yy + 9, fill: "var(--muted)", "font-size": 9 });
    vLbl.textContent = Math.round(b.volume).toLocaleString("en-IN");
    svg.append(vLbl);
  });
  return h("div", { class: "of-chart-box" }, svg,
    h("div", { class: "of-legend" },
      h("span", {}, h("i", { style: "background:var(--pos)" }), "Aggressive Buy Vol"),
      h("span", {}, h("i", { style: "background:var(--neg)" }), "Aggressive Sell Vol"),
      h("span", {}, h("i", { style: "background:var(--control)" }), "Unknown Vol"),
      h("span", {}, h("i", { style: "border:1.5px solid var(--warn);background:transparent" }), `POC ${profile.poc ?? "—"}`),
      h("span", {}, h("i", { style: "background:var(--accent-tint)" }), `70% Value Area (${profile.val ?? "—"} – ${profile.vah ?? "—"})`),
      ltp ? h("span", {}, `LTP: ${fmtNum(ltp)}`) : null));
}

async function renderProfile() {
  const data = await api(`volume-profile/${encodeURIComponent(st.symbol)}?interval=${encodeURIComponent(st.interval)}`);
  const p = data.profile || {};
  const symInput = h("input", { type: "text", value: st.symbol, maxlength: 40, "aria-label": "Volume profile symbol" });
  const ivSel = h("select", { "aria-label": "Profile interval", onchange: (e) => { st.interval = e.target.value; loadView(); } },
    ["5m", "15m", "1h", "1d"].map((iv) => h("option", { value: iv, selected: st.interval === iv }, iv)));
  const goBtn = h("button", { type: "button", class: "of-btn primary", onclick: () => { st.symbol = symInput.value.trim().toUpperCase() || "INFY"; loadView(); } }, "Load Profile");

  shell.body.replaceChildren(h("div", { class: "of-stack" },
    h("div", { class: "of-toolbar" }, symInput, ivSel, goBtn, badge(p.source || "UNAVAILABLE", srcKind(p.source))),
    h("div", { class: "ws-metrics" },
      metric("POC", p.poc != null ? fmtNum(p.poc) : "—"),
      metric("VAH (70%)", p.vah != null ? fmtNum(p.vah) : "—"),
      metric("VAL (70%)", p.val != null ? fmtNum(p.val) : "—"),
      metric("Session VWAP", p.vwap != null ? fmtNum(p.vwap) : "—"),
      metric("Buy Vol", Math.round(p.buy_volume || 0).toLocaleString("en-IN"), "pos"),
      metric("Sell Vol", Math.round(p.sell_volume || 0).toLocaleString("en-IN"), "neg"),
      metric("Coverage %", `${p.coverage_pct ?? 0}%`)),
    panel(`${data.symbol} — Volume-at-Price Distribution (${data.interval})`, buildVapSvg(p, data.ltp))));
}

// ---- D. Edge Analytics & Backtesting -----------------------------------------------------------
async function renderEdge() {
  const data = await api("edge?days=30");
  const out = data.outcomes || {};
  const modeSel = h("select", { name: "mode", "aria-label": "Backtest mode" },
    [["combined", "Combined Flow + OB"], ["ob_only", "Order Block Only"], ["flow_only", "Order Flow Only"]].map(([v, l]) => h("option", { value: v }, l)));
  const confSel = h("select", { name: "min_confluence", "aria-label": "Minimum confluence" },
    [3, 4, 5].map((n) => h("option", { value: String(n), selected: n === 4 }, `${n}/5`)));
  const ivSel = h("select", { name: "timeframe", "aria-label": "Backtest timeframe" },
    ["5m", "15m", "1h", "1d"].map((iv) => h("option", { value: iv, selected: iv === st.interval }, iv)));
  const stopSel = h("select", { name: "stop_rule", "aria-label": "Stop rule" },
    [["atr50", "0.5x ATR beyond zone"], ["zone25", "0.25x Zone width"]].map(([v, l]) => h("option", { value: v }, l)));
  const vwapSel = h("select", { name: "vwap_filter", "aria-label": "VWAP filter" },
    [["all", "All"], ["aligned", "VWAP Aligned"], ["opposing", "VWAP Opposing"]].map(([v, l]) => h("option", { value: v }, l)));
  const todSel = h("select", { name: "session_window", "aria-label": "Session window" },
    [["all", "All session"], ["10:00-14:30", "10:00–14:30 IST"]].map(([v, l]) => h("option", { value: v }, l)));
  const slipInp = h("input", { name: "slippage_bps", type: "number", min: "0", max: "50", value: "5", "aria-label": "Slippage bps" });

  const btOut = h("div", { "data-testid": "of-backtest-output" }, st.lastBt ? renderBtResult(st.lastBt) : stateMsg("empty", "Run a backtest to compare In-Sample vs Out-of-Sample vs Random Control after realistic Indian equity costs."));
  const form = h("form", { class: "of-bt-form", onsubmit: async (e) => {
    e.preventDefault();
    btOut.replaceChildren(stateMsg("loading", "Running cost-aware backtest (strictly closed bars, no look-ahead)…"));
    const fd = new FormData(form);
    try {
      const res = await api("backtest", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          mode: fd.get("mode"),
          min_confluence: Number(fd.get("min_confluence")),
          timeframe: fd.get("timeframe"),
          stop_rule: fd.get("stop_rule"),
          vwap_filter: fd.get("vwap_filter"),
          session_window: fd.get("session_window"),
          slippage_bps: Number(fd.get("slippage_bps")),
        }),
      });
      st.lastBt = res;
      btOut.replaceChildren(renderBtResult(res));
    } catch (err) {
      btOut.replaceChildren(stateMsg("error", err.message));
    }
  } },
    h("label", { class: "of-bt-field" }, "Mode", modeSel),
    h("label", { class: "of-bt-field" }, "Confluence", confSel),
    h("label", { class: "of-bt-field" }, "Timeframe", ivSel),
    h("label", { class: "of-bt-field" }, "Stop Rule", stopSel),
    h("label", { class: "of-bt-field" }, "VWAP Side", vwapSel),
    h("label", { class: "of-bt-field" }, "Time of Day", todSel),
    h("label", { class: "of-bt-field" }, "Slippage (bps)", slipInp),
    h("button", { type: "submit", class: "of-btn primary" }, "Run Backtest"));

  shell.body.replaceChildren(h("div", { class: "of-stack" },
    h("div", { class: "ws-metrics" },
      metric("Live Alert Outcomes", String(out.total_outcomes ?? 0)),
      metric("Avg 15m Ret", out.avg_ret_15m_pct == null ? "—" : fmtPct(out.avg_ret_15m_pct)),
      metric("Avg Close Ret", out.avg_ret_close_pct == null ? "—" : fmtPct(out.avg_ret_close_pct)),
      metric("Target First", String(out.target_first ?? 0), "pos"),
      metric("Stop First", String(out.stop_first ?? 0), "neg"),
      metric("Avg MFE / MAE", out.avg_mfe_pct == null ? "—" : `${fmtNum(out.avg_mfe_pct, 2)}% / ${fmtNum(out.avg_mae_pct, 2)}%`)),
    panel("Cost-Aware Backtester (In-Sample / Out-of-Sample / Random Control)", [form, h("div", { style: "margin-top:10px" }, btOut)]),
    panel("Saved Backtest Runs", table([
      { key: "created_at", label: "Run", render: (r) => fmtTime(r.created_at) },
      { key: "mode", label: "Mode" },
      { key: "timeframe", label: "TF" },
      { key: "sample_count", label: "Trades", num: true },
      { key: "verdict", label: "Verdict", render: (r) => badge(r.edge_verdict, VERDICT_KIND[r.edge_verdict] || "") },
      { key: "net", label: "Net Exp %", num: true, render: (r) => r.summary?.overall?.expectancy_net_pct == null ? "—" : fmtPct(r.summary.overall.expectancy_net_pct, 3) },
      { key: "oos", label: "OOS Net %", num: true, render: (r) => r.summary?.out_of_sample?.expectancy_net_pct == null ? "—" : fmtPct(r.summary.out_of_sample.expectancy_net_pct, 3) },
    ], data.backtests || [], { empty: "No backtests saved yet." }))));
}

function renderBtResult(res) {
  const rows = [
    { label: "Overall", ...res.overall },
    { label: "In-Sample (60%)", ...res.in_sample },
    { label: "Out-of-Sample (40%)", ...res.out_of_sample },
    { label: "Random Control", ...res.random_control },
  ];
  return h("div", { class: "of-stack" },
    h("div", { class: "of-toolbar" },
      badge(res.edge_verdict, VERDICT_KIND[res.edge_verdict] || ""),
      h("span", { class: "of-muted" }, `${res.sample_count} trades across ${res.symbols_tested ?? "—"} symbols · ${res.disclaimer}`)),
    table([
      { key: "label", label: "Split" },
      { key: "sample_count", label: "Trades", num: true },
      { key: "win_rate_pct", label: "Win%", num: true, render: (r) => r.win_rate_pct == null ? "—" : `${r.win_rate_pct}%` },
      { key: "avg_r", label: "Avg Net R", num: true, render: (r) => r.avg_r == null ? "—" : fmtNum(r.avg_r, 3) },
      { key: "gross_expectancy_pct", label: "Gross %", num: true, render: (r) => r.gross_expectancy_pct == null ? "—" : fmtPct(r.gross_expectancy_pct, 3) },
      { key: "total_cost_pct", label: "Costs %", num: true, render: (r) => r.total_cost_pct == null ? "—" : `${fmtNum(r.total_cost_pct, 3)}%` },
      { key: "expectancy_net_pct", label: "Net Exp %", num: true, render: (r) => r.expectancy_net_pct == null ? "—" : h("span", { class: r.expectancy_net_pct > 0 ? "of-pos" : "of-neg" }, fmtPct(r.expectancy_net_pct, 3)) },
      { key: "profit_factor", label: "PF", num: true, render: (r) => r.profit_factor == null ? "—" : fmtNum(r.profit_factor, 2) },
      { key: "max_drawdown_pct", label: "Max DD%", num: true, render: (r) => r.max_drawdown_pct == null ? "—" : `${fmtNum(r.max_drawdown_pct, 2)}%` },
      { key: "hits", label: "Tgt / Stop", num: true, render: (r) => `${r.target_first_count ?? 0} / ${r.stop_first_count ?? 0}` },
    ], rows, { empty: "No trades generated." }));
}

async function loadView() {
  if (!shell) return;
  shell.tabs.replaceChildren(tabs("order-flow", VIEWS, current));
  shell.body.replaceChildren(stateMsg("loading", "Loading Order Flow Intelligence…"));
  try {
    if (current === "blocks") await renderBlocks();
    else if (current === "profile") await renderProfile();
    else if (current === "edge") await renderEdge();
    else await renderFlow(false);
  } catch (err) {
    shell.body.replaceChildren(stateMsg("error", `Order Flow unavailable: ${err.message}`));
  }
}

onView("order-flow", async (r) => {
  root = r;
  if (!shell || !root.contains(shell.body)) buildShell();
  const sub = subview("flow");
  current = VIEWS.some(([id]) => id === sub) ? sub : "flow";
  await loadView();
});

poll("order-flow", () => {
  if (shell && current === "flow" && !document.activeElement?.closest?.("#ws-order-flow input, #ws-order-flow select")) {
    renderFlow(false).catch(() => {});
  }
}, 20000, "order-flow");
