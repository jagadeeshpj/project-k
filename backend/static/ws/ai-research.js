import { h, panel, table, metric, badge, stateMsg, tabs, subview, onView, safeRead, selectSymbol, fmtNum, fmtPct, fmtMoney, fmtTime, updatedTag, tone } from "/assets/ws/ui.js";
import { NexusStore } from "/assets/nexus-store.js";
import { mountGatePanel } from "/assets/ws/gate-panel.js";
import { mountScenarios } from "/assets/ws/forecast.js";
import { symbolNews } from "/assets/ws/news-ui.js";

// Unified AI RESEARCH workspace (#ai-research; keeps #research-terminal/* compatibility routes intact).
// Exactly 1 tab strip with 5 tabs, zero nesting: Technical | Fundamental | News & Events | Order Flow | AI Reviews.
// Strictly read-only except launching individual research runs via existing POST /api/research/sessions
// and opening the single shared Paper Order Ticket drawer via nexus:open-paper-ticket.

const VIEWS = [
  ["technical", "Technical"],
  ["fundamental", "Fundamental"],
  ["news-events", "News & Events"],
  ["order-flow", "Order Flow"],
  ["ai-reviews", "AI Reviews"],
];
const TAB_ALIAS = {
  overview: "technical",
  technicals: "technical",
  scenarios: "technical",
  financials: "fundamental",
  peers: "fundamental",
  corporate: "news-events",
  news: "news-events",
  ownership: "fundamental",
  runs: "ai-reviews",
};
const PROV = { V: "VERIFIED", C: "COMPUTED", AI: "AI GENERATED", "–": "MISSING" };
const SYMBOL_RE = /^[A-Z0-9:&._-]{1,54}$/;
const VERDICT_KIND = {
  "BUY ELIGIBLE": "pos",
  WATCH: "info",
  HOLD: "warn",
  AVOID: "neg",
  BLOCKED: "neg",
  "INSUFFICIENT DATA": "warn",
};

// Re-exported for ws/buddy-drawer.js compatibility
export const prov = (code) => h("abbr", { class: `rt-prov rt-prov-${code === "–" ? "miss" : code.toLowerCase()}`, title: PROV[code] || code }, code);
const fig = (value, code, text) => h("span", { class: "rt-fig" }, value == null ? "—" : text ?? String(value), prov(value == null ? "–" : code));
const unavailable = (what, reason) => stateMsg("unavailable", `${what} unavailable: ${reason}`);
const list = (items, empty) => (items?.length ? h("ul", { class: "air-list" }, items.map((i) => h("li", {}, i.text, " ", prov(i.provenance || "C")))) : stateMsg("empty", empty));
const safeLink = (u) => /^https:\/\//i.test(u || "");

let symbol = NexusStore.get("symbol") || "";
let chartInst = null;
let chartInterval = "5m";
let chartShowSma = true;
let chartShowVol = true;
let lastKey = "";
let lastAt = 0;
const statusEl = h("span", { class: "air-status", role: "status", "aria-live": "polite" });

function computeVerdict(analysis, decision) {
  if (!analysis) return { verdict: "INSUFFICIENT DATA", reason: "Analysis payload unavailable.", consensus: "—", gate: "UNAVAILABLE" };
  const gateVerdict = analysis.gate?.state === "ok" ? analysis.gate.verdict : "UNAVAILABLE";
  const reports = decision?.reports || [];
  const validVotes = reports.filter((r) => r.source !== "Unavailable" && ["BUY", "HOLD", "REJECT"].includes(r.verdict));
  const buyVotes = validVotes.filter((r) => r.verdict === "BUY" && !(r.objections || []).length).length;
  const consensus = reports.length ? `${buyVotes}/5` : "—";
  const hasStalePrice = analysis.price?.state !== "ok" || /STALE|UNAVAILABLE/i.test(String(analysis.price?.source || ""));

  if (analysis.blocked || gateVerdict === "BLOCKED") {
    return { verdict: "BLOCKED", reason: "Issuer compliance hold or deterministic block is active.", consensus, gate: gateVerdict };
  }
  if (hasStalePrice) {
    const reason = analysis.price?.state !== "ok"
      ? (gateVerdict === "PASS"
        ? "Market closed / no fresh quote for this symbol; failing closed (Investor Gate PASS on file)."
        : (analysis.price?.reason || "Price unavailable."))
      : "Market price is stale or unavailable; failing closed.";
    return { verdict: "INSUFFICIENT DATA", reason, consensus, gate: gateVerdict };
  }
  if (decision?.action === "BUY" && buyVotes === 5 && gateVerdict === "PASS") {
    return { verdict: "BUY ELIGIBLE", reason: "All 5 specialists approved and deterministic Investor Gate passed. Manual paper-order review still required.", consensus, gate: gateVerdict };
  }
  if (decision?.action === "REJECT" || decision?.action === "SELL" || (analysis.reasons_to_avoid?.length && !analysis.reasons_to_buy?.length)) {
    return { verdict: "AVOID", reason: decision?.reason || analysis.reasons_to_avoid?.[0]?.text || "Specialist review or risk signals advise avoiding.", consensus, gate: gateVerdict };
  }
  if (gateVerdict === "HOLD" || decision?.action === "HOLD") {
    return { verdict: "HOLD", reason: analysis.gate?.reasons?.join("; ") || decision?.reason || "Hold off on entry pending stronger evidence or gate resolution (does not mean you hold shares).", consensus, gate: gateVerdict };
  }
  if (analysis.reasons_to_buy?.length) {
    return { verdict: "WATCH", reason: "Constructive signals present, but full 5/5 specialist approval + PASS gate is not yet met.", consensus, gate: gateVerdict };
  }
  return { verdict: "INSUFFICIENT DATA", reason: "No complete 5-specialist decision or verified signal set available yet.", consensus, gate: gateVerdict };
}

function buildHeader(root, analysis, vInfo) {
  const input = h("input", { type: "text", id: "rt-symbol", "aria-label": "Symbol", placeholder: "e.g. INFY", value: symbol, maxlength: 54, autocomplete: "off" });
  const go = () => {
    const next = input.value.trim().toUpperCase();
    if (SYMBOL_RE.test(next)) selectSymbol(next);
    else statusEl.textContent = "Enter an exchange symbol (letters, digits, : & . _ -).";
  };
  const analyse = async () => {
    if (!symbol) { statusEl.textContent = "Select a symbol first."; return; }
    statusEl.textContent = "Starting research run…";
    try {
      const response = await fetch("/api/research/sessions", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode: "individual", symbols: [symbol] }),
      });
      const body = await response.json();
      if (!response.ok) throw new Error(typeof body.detail === "string" ? body.detail : "The research run was rejected.");
      statusEl.textContent = `Research run ${body.research_id} started for ${symbol}.`;
      if (activeTab() === "ai-reviews") render(root, true);
    } catch (error) { statusEl.textContent = `Could not start research: ${error.message}`; }
  };

  const priceObj = analysis?.price;
  const exch = symbol.startsWith("BSE:") ? "BSE" : (analysis?.exchange || "NSE");
  const src = priceObj?.state === "ok" ? priceObj.source : "UNAVAILABLE";
  const freshKind = /LIVE/i.test(src) ? "pos" : /SIMULATED/i.test(src) ? "info" : /STALE|UNAVAILABLE/i.test(src) ? "neg" : "warn";

  return h("div", { class: "air-sticky" },
    h("form", { class: "air-bar", onsubmit: (e) => { e.preventDefault(); go(); } },
      h("label", { for: "rt-symbol" }, "Symbol"),
      input,
      h("button", { type: "submit" }, "Load"),
      h("button", { type: "button", class: "primary", id: "rt-analyse", onclick: analyse }, "Analyse"),
      h("button", { type: "button", id: "rt-buddy", onclick: () => window.dispatchEvent(new CustomEvent("nexus:buddy-open", { detail: { symbol, workspace: "ai-research" } })) }, "Ask Buddy"),
      h("div", { class: "air-actions" },
        h("button", {
          type: "button",
          class: "primary",
          id: "air-review-order",
          dataset: { testid: "review-paper-order" },
          onclick: () => window.dispatchEvent(new CustomEvent("nexus:open-paper-ticket", { detail: { symbol: symbol || "INFY", side: "BUY" } })),
        }, "Review Paper Order")),
      statusEl),
    symbol ? h("div", { class: "air-summary-row" },
      h("span", { class: "air-sym-title" }, h("strong", {}, symbol), analysis?.name ? h("span", {}, analysis.name) : null),
      badge(exch, ""),
      priceObj?.state === "ok"
        ? h("span", { class: "air-price" }, fmtMoney(priceObj.value), " ", h("span", { class: tone(priceObj.change_pct) === "pos" ? "air-pos" : tone(priceObj.change_pct) === "neg" ? "air-neg" : "air-muted" }, fmtPct(priceObj.change_pct)), " ", prov("V"))
        : badge("PRICE UNAVAILABLE", "warn"),
      badge(src, freshKind),
      priceObj?.observed_at ? h("span", { class: "air-muted" }, `Quote ${fmtTime(priceObj.observed_at)}`) : null,
      updatedTag(Date.now(), { label: "Updated", testid: "ai-research-last-updated" }),
      (() => {
        const b = badge(vInfo.verdict === "HOLD" ? "HOLD OFF" : vInfo.verdict, VERDICT_KIND[vInfo.verdict] || "warn");
        if (vInfo.verdict === "HOLD") b.title = "Hold off — entry not approved (does not mean you hold shares)";
        return b;
      })(),
      h("span", { class: "air-muted" }, `Consensus: ${vInfo.consensus}`),
      badge(`Gate: ${vInfo.gate}`, vInfo.gate === "PASS" ? "pos" : vInfo.gate === "BLOCKED" ? "neg" : "warn")) : null);
}

async function mountPriceChart(host) {
  if (chartInst) { try { chartInst.remove(); } catch {} chartInst = null; }
  if (!symbol || !SYMBOL_RE.test(symbol)) {
    host.replaceChildren(stateMsg("empty", "Select a valid exchange symbol to display its candlestick chart."));
    return;
  }
  const { data, error } = await safeRead(`candles/${encodeURIComponent(symbol)}?interval=${encodeURIComponent(chartInterval)}`);
  const bars = Array.isArray(data) ? data : (data?.candles || data?.bars || []);
  if (error || !bars.length) {
    host.replaceChildren(stateMsg("unavailable", error ? `Chart candles unavailable: ${error}` : `No ${chartInterval} candle bars cached for ${symbol}.`));
    return;
  }
  if (!window.LightweightCharts) {
    host.replaceChildren(stateMsg("unavailable", "Lightweight Charts library not loaded."));
    return;
  }
  const canvas = h("div", { class: "air-chart-canvas" });
  host.replaceChildren(canvas);
  const w = Math.max(300, host.clientWidth || 620);
  const istTickFmt = new Intl.DateTimeFormat("en-IN", { timeZone: "Asia/Kolkata", hour: "2-digit", minute: "2-digit", hour12: false });
  const istDateFmt = new Intl.DateTimeFormat("en-IN", { timeZone: "Asia/Kolkata", day: "2-digit", month: "short" });
  const fmtChartTime = (t) => {
    if (typeof t === "string") return t;
    if (t && typeof t === "object" && "year" in t) return `${t.year}-${String(t.month).padStart(2, "0")}-${String(t.day).padStart(2, "0")}`;
    const d = new Date(Number(t) * 1000);
    return Number.isNaN(d.getTime()) ? String(t) : (chartInterval === "1d" ? istDateFmt.format(d) : istTickFmt.format(d));
  };
  const chart = window.LightweightCharts.createChart(canvas, {
    width: w,
    height: 290,
    layout: { background: { color: "transparent" }, textColor: "#94a3b8" },
    grid: { vertLines: { color: "rgba(148,163,184,0.12)" }, horzLines: { color: "rgba(148,163,184,0.12)" } },
    rightPriceScale: { borderColor: "rgba(148,163,184,0.2)" },
    localization: { timeFormatter: (t) => `${fmtChartTime(t)}${chartInterval !== "1d" ? " IST" : ""}` },
    timeScale: { borderColor: "rgba(148,163,184,0.2)", timeVisible: chartInterval !== "1d", tickMarkFormatter: (t) => fmtChartTime(t) },
  });
  chartInst = chart;
  const formatted = bars.map((b) => {
    const rawT = b.time ?? b.timestamp ?? b.ts;
    const t = typeof rawT === "number" ? rawT : (rawT ? Math.floor(Date.parse(rawT) / 1000) : null);
    return t ? { time: chartInterval === "1d" && typeof rawT === "string" ? rawT.slice(0, 10) : t, open: Number(b.open), high: Number(b.high), low: Number(b.low), close: Number(b.close), value: Number(b.volume || 0) } : null;
  }).filter(Boolean).sort((a, b) => (a.time > b.time ? 1 : a.time < b.time ? -1 : 0));

  const seen = new Set();
  const dedup = formatted.filter((b) => (seen.has(b.time) ? false : (seen.add(b.time), true)));
  if (!dedup.length) {
    host.replaceChildren(stateMsg("empty", "No valid timestamped candles returned."));
    return;
  }
  const LWC = window.LightweightCharts;
  const candles = chart.addSeries
    ? chart.addSeries(LWC.CandlestickSeries, { upColor: "#22c55e", downColor: "#ef4444", borderVisible: false, wickUpColor: "#22c55e", wickDownColor: "#ef4444" })
    : chart.addCandlestickSeries({ upColor: "#22c55e", downColor: "#ef4444", borderVisible: false, wickUpColor: "#22c55e", wickDownColor: "#ef4444" });
  candles.setData(dedup);
  if (chartShowVol) {
    const vol = chart.addSeries
      ? chart.addSeries(LWC.HistogramSeries, { color: "rgba(56,189,248,0.35)", priceFormat: { type: "volume" }, priceScaleId: "" })
      : chart.addHistogramSeries({ color: "rgba(56,189,248,0.35)", priceFormat: { type: "volume" }, priceScaleId: "" });
    vol.priceScale().applyOptions({ scaleMargins: { top: 0.8, bottom: 0 } });
    vol.setData(dedup.map((d) => ({ time: d.time, value: d.value })));
  }
  if (chartShowSma && dedup.length >= 20) {
    const smaData = [];
    let sum = 0;
    for (let i = 0; i < dedup.length; i++) {
      sum += dedup[i].close;
      if (i >= 20) sum -= dedup[i - 20].close;
      if (i >= 19) smaData.push({ time: dedup[i].time, value: Number((sum / 20).toFixed(2)) });
    }
    const sma = chart.addSeries
      ? chart.addSeries(LWC.LineSeries, { color: "#f59e0b", lineWidth: 1.5, title: "SMA 20" })
      : chart.addLineSeries({ color: "#f59e0b", lineWidth: 1.5, title: "SMA 20" });
    sma.setData(smaData);
  }
  chart.timeScale().fitContent();
}

function buildVerdictCard(analysis, decision, vInfo, gateBox) {
  const supporting = analysis?.reasons_to_buy || [];
  const against = analysis?.reasons_to_avoid || [];
  const objections = (decision?.reports || []).flatMap((r) => (r.objections || []).filter(Boolean).map((o) => ({ text: `${r.agent}: ${o}`, provenance: "AI" })));
  const entry = analysis?.entry_conditions || [];
  const risks = analysis?.downside_risks || [];
  const order = decision?.order;

  return panel("Final AI Verdict & Risk Framing", h("div", {},
    h("div", { class: "air-verdict-head" },
      (() => {
        const b = badge(vInfo.verdict === "HOLD" ? "HOLD OFF" : vInfo.verdict, VERDICT_KIND[vInfo.verdict] || "warn");
        if (vInfo.verdict === "HOLD") b.title = "Hold off — entry not approved (does not mean you hold shares)";
        return b;
      })(),
      badge("COMPUTED / AI", "info"),
      h("span", { class: "air-muted" }, `Consensus ${vInfo.consensus} · Gate ${vInfo.gate}`)),
    h("p", { class: "air-verdict-reason" }, vInfo.reason),
    h("dl", { class: "air-kv" },
      h("div", {}, h("dt", {}, "Stop-loss"), h("dd", {}, order?.stop != null ? fmtMoney(order.stop) : "Not recorded")),
      h("div", {}, h("dt", {}, "Target"), h("dd", {}, order?.target != null ? fmtMoney(order.target) : "Not recorded")),
      h("div", {}, h("dt", {}, "Data freshness"), h("dd", {}, analysis?.price?.source || "UNAVAILABLE")),
      h("div", {}, h("dt", {}, "Change condition"), h("dd", {}, vInfo.verdict === "BUY ELIGIBLE" ? "Freshness loss or any rejection" : "5/5 specialist approvals + PASS gate"))),
    h("h3", { class: "air-sec-h" }, "Reasons supporting"),
    list(supporting, "No supporting signals from available data."),
    h("h3", { class: "air-sec-h" }, "Reasons against & conflicts"),
    list([...against, ...objections], "No blocking signals or objections recorded."),
    h("h3", { class: "air-sec-h" }, "Entry conditions & invalidation"),
    list(entry, "None computed yet."),
    h("h3", { class: "air-sec-h" }, "Downside risks"),
    list(risks, "None computed yet."),
    h("h3", { class: "air-sec-h" }, "Investor Gate"),
    gateBox));
}

// ---- 5 Tabs ----
async function tabTechnical(body) {
  const { data, error } = await safeRead(`scanner/trend-alignment?symbol=${encodeURIComponent(symbol)}`);
  const scenBox = h("div", {});
  const parts = [];
  if (error) {
    parts.push(unavailable("Trend alignment", error));
  } else {
    parts.push(
      h("div", { class: "rt-metrics" },
        metric("Overall trend", h("span", {}, data.overall || "—", prov("C"))),
        metric("RSI 14 (daily)", fig(data.stock?.rsi_14_daily, "C", fmtNum(data.stock?.rsi_14_daily, 1)))),
      table([
        { key: "name", label: "Timeframe" },
        { key: "state", label: "State", render: (r) => h("span", {}, r.state, prov(r.state === "INSUFFICIENT_DATA" ? "–" : "C")) },
        { key: "detail", label: "Detail" },
      ], ["weekly", "daily", "hourly"].map((k) => {
        const tf = data.stock?.[k] || {};
        const detail = tf.close != null && tf.ma != null
          ? `Close ${fmtMoney(tf.close)} vs MA ${fmtMoney(tf.ma)}${tf.samples != null ? ` (${tf.samples} bars)` : ""}`
          : tf.required != null ? `Need ${tf.required} bars (have ${tf.samples ?? 0})` : "—";
        return { name: k, state: tf.state ?? "INSUFFICIENT_DATA", detail };
      })),
      ...(data.data_warnings || []).map((w) => h("p", { class: "rt-note" }, w)),
    );
  }
  parts.push(h("h3", { class: "air-sec-h" }, "Bullish / Neutral / Bearish Scenarios & Forecast Limitations"), scenBox);
  body.replaceChildren(...parts);
  mountScenarios(scenBox, symbol).catch((e) => scenBox.replaceChildren(stateMsg("unavailable", e.message)));
}

function peEpsCalculator() {
  const eps = h("input", { type: "number", step: "0.1", value: "50", "aria-label": "Trailing EPS INR" });
  const growth = h("input", { type: "number", step: "0.5", value: "12", "aria-label": "Annual EPS growth %" });
  const pe = h("input", { type: "number", step: "0.5", value: "25", "aria-label": "Target P/E multiple" });
  const yrs = h("input", { type: "number", min: "1", max: "15", value: "3", "aria-label": "Years" });
  const out = h("div", { class: "air-calc-out" }, "Adjust inputs to compute an illustrative target.");
  const calc = () => {
    const e = Number(eps.value), g = Number(growth.value) / 100, m = Number(pe.value), y = Math.max(1, Number(yrs.value) || 1);
    if (!Number.isFinite(e) || !Number.isFinite(g) || !Number.isFinite(m) || e <= 0 || m <= 0) {
      out.textContent = "Enter positive EPS and P/E multiple.";
      return;
    }
    const fwdEps = e * Math.pow(1 + g, y);
    const implied = fwdEps * m;
    out.textContent = `Year-${y} EPS: ₹${fmtNum(fwdEps)} · Implied price at ${m}× P/E: ₹${fmtNum(implied)} (MANUAL INPUT — NOT A FORECAST)`;
  };
  for (const el of [eps, growth, pe, yrs]) el.addEventListener("input", calc);
  calc();
  return h("details", { class: "air-advanced", id: "air-pe-calc" },
    h("summary", {}, "Advanced: Manual P/E & EPS Calculator (Computed — Manual Input)"),
    h("div", { class: "air-adv-row" },
      h("label", { class: "air-field" }, "Current EPS (₹)", eps),
      h("label", { class: "air-field" }, "EPS Growth (%/yr)", growth),
      h("label", { class: "air-field" }, "Target P/E (×)", pe),
      h("label", { class: "air-field" }, "Horizon (yrs)", yrs)),
    out);
}

async function tabFundamental(body) {
  const pre = await safeRead(`buddy-analysis/${encodeURIComponent(symbol)}`);
  const parts = [];
  if (pre.error) {
    parts.push(unavailable("Financial statements", pre.error));
  } else if (pre.data.financials?.state !== "ok") {
    parts.push(unavailable("Financial statements", pre.data.financials?.reason || "no ISIN or statements for this instrument"));
  } else {
    const { data, error } = await safeRead(`investment/financials/${encodeURIComponent(symbol)}`);
    if (error) parts.push(unavailable("Financial statements", error));
    else {
      const cell = (key, d = 2) => (r) => fig(r[key], "V", fmtNum(r[key], d));
      parts.push(
        table([
          { key: "period_ending", label: "Period" },
          { key: "revenue_cr", label: "Revenue (Cr)", num: true, render: cell("revenue_cr") },
          { key: "net_profit_cr", label: "Net profit (Cr)", num: true, render: cell("net_profit_cr") },
          { key: "operating_margin_pct", label: "Op. margin %", num: true, render: (r) => fig(r.operating_margin_pct, "C", fmtNum(r.operating_margin_pct, 1)) },
          { key: "revenue_yoy_pct", label: "Revenue YoY", num: true, render: (r) => fig(r.revenue_yoy_pct, "C", fmtPct(r.revenue_yoy_pct, 1)) },
          { key: "diluted_eps", label: "Diluted EPS", num: true, render: cell("diluted_eps") },
        ], data.rows, { empty: "The data provider returned no statements: " + Object.entries(data.sources || {}).map(([k, v]) => `${k} ${v.status}`).join("; ") }),
        h("p", { class: "rt-note" }, data.limitations || "Unverified fundamentals cannot produce long-term or multibagger eligibility."));
    }
  }
  // Peers inside Fundamental
  const peerBox = h("div", {});
  parts.push(h("h3", { class: "air-sec-h" }, "Sector Peers"), peerBox);
  parts.push(peEpsCalculator());
  body.replaceChildren(...parts);

  const scan = await safeRead("scanner");
  if (scan.error) { peerBox.replaceChildren(unavailable("Peer list", scan.error)); return; }
  const me = (scan.data || []).find((r) => r.symbol === symbol);
  if (!me?.sector) { peerBox.replaceChildren(unavailable("Peers", `no sector classification for ${symbol}`)); return; }
  const peers = scan.data.filter((r) => r.sector === me.sector);
  peerBox.replaceChildren(
    h("p", { class: "rt-note" }, `Sector: ${me.sector}`),
    table([
      { key: "symbol", label: "Symbol", render: (r) => h("button", { type: "button", class: "rt-link", onclick: () => selectSymbol(r.symbol) }, r.symbol) },
      { key: "price", label: "Price", num: true, render: (r) => fig(r.price, "V", fmtNum(r.price)) },
      { key: "change_pct", label: "Change", num: true, render: (r) => fig(r.change_pct, "V", fmtPct(r.change_pct)) },
    ], peers));
}

async function tabNewsEvents(body) {
  const [corpRes, newsEl] = await Promise.all([
    safeRead(`intelligence/events?symbol=${encodeURIComponent(symbol)}`),
    symbolNews(symbol).catch((e) => stateMsg("unavailable", `News unavailable: ${e.message}`)),
  ]);
  const corpEl = corpRes.error
    ? unavailable("Corporate intelligence", corpRes.error)
    : table([
      { key: "published_at", label: "Published", render: (r) => fmtTime(r.published_at) },
      { key: "category", label: "Category" },
      { key: "title", label: "Event", render: (r) => h("span", {}, r.title, prov("V"), r.url && safeLink(r.url) ? h("a", { href: r.url, target: "_blank", rel: "noopener noreferrer", style: "margin-left:6px;color:var(--accent)" }, "Source") : null) },
      { key: "materiality", label: "Materiality", num: true },
    ], corpRes.data, { empty: `No corporate intelligence events on file for ${symbol}. Absence of events is not evidence of safety.` });
  body.replaceChildren(
    h("h3", { class: "air-sec-h" }, "Verified Material News"),
    newsEl,
    h("h3", { class: "air-sec-h" }, "Corporate Announcements & Filings"),
    corpEl);
}

async function tabOrderFlow(body) {
  const symBase = symbol.replace(/^(NSE|BSE):/i, "").toUpperCase();
  const [vpRes, blkRes] = await Promise.all([
    safeRead(`order-flow/volume-profile/${encodeURIComponent(symBase)}`),
    safeRead("order-flow/order-blocks?interval=5m"),
  ]);
  if (vpRes.error) {
    body.replaceChildren(unavailable("Order flow / volume profile", `${vpRes.error} (Order Flow covers NSE F&O instruments with cached depth/bars only.)`));
    return;
  }
  const vp = vpRes.data || {};
  const vpSource = vp.bar_source || vp.profile?.source || vp.data_source || "UNAVAILABLE";
  const p = vp.profile || {};
  const bins = (p.bins || []).slice(-18);
  const maxBin = Math.max(1, ...bins.map((b) => Number(b.volume ?? b.total ?? 0)));
  const myBlocks = [...(blkRes.data?.active || []), ...(blkRes.data?.excluded || [])].filter((b) => String(b.symbol || "").toUpperCase() === symBase);

  body.replaceChildren(
    h("p", { class: "rt-note" }, badge("NSE F&O ORDER FLOW", "info"), " Data source: ", badge(vpSource, /LIVE/i.test(vpSource) ? "pos" : "warn"), " · Signals never override 5-specialist consensus or Risk Guardian."),
    h("div", { class: "rt-metrics" },
      metric("POC", fig(p.poc, "C", fmtNum(p.poc))),
      metric("VAH / VAL (70%)", p.vah != null && p.val != null ? `${fmtNum(p.vah)} / ${fmtNum(p.val)}` : "—"),
      metric("Session VWAP", fig(p.vwap, "C", fmtNum(p.vwap))),
      metric("Buy / Sell Vol", p.buy_volume != null ? `${Math.round(p.buy_volume).toLocaleString("en-IN")} / ${Math.round(p.sell_volume || 0).toLocaleString("en-IN")}` : "—"),
      metric("Coverage %", p.coverage_pct != null ? `${p.coverage_pct}%` : "—")),
    bins.length ? h("div", { class: "air-vp-bars" }, bins.map((b) => {
      const tot = Number(b.volume ?? b.total ?? 0);
      const buyVol = Number(b.buy_volume ?? b.buy ?? 0);
      const sellVol = Number(b.sell_volume ?? b.sell ?? 0);
      const unkVol = Number(b.unknown_volume ?? b.unknown ?? Math.max(0, tot - buyVol - sellVol));
      const isPoc = p.poc != null && Math.abs(Number(b.price) - Number(p.poc)) < 1e-6;
      const buyW = (100 * buyVol) / maxBin;
      const sellW = (100 * sellVol) / maxBin;
      const unkW = (100 * unkVol) / maxBin;
      return h("div", { class: "air-vp-row" },
        h("span", { class: isPoc ? "air-vp-poc" : "air-muted" }, `${fmtNum(b.price)}${isPoc ? " POC" : ""}`),
        h("div", { class: "air-vp-track" },
          h("i", { class: "air-vp-buy", style: `width:${buyW.toFixed(1)}%` }),
          h("i", { class: "air-vp-sell", style: `width:${sellW.toFixed(1)}%` }),
          h("i", { class: "air-vp-unk", style: `width:${unkW.toFixed(1)}%` })),
        h("span", { class: "air-muted", style: "text-align:right" }, Math.round(tot).toLocaleString("en-IN")));
    })) : stateMsg("empty", "No volume-at-price histogram bins available for this symbol."),
    h("h3", { class: "air-sec-h" }, "Order Blocks (Closed-Candle Only)"),
    table([
      { key: "side", label: "Side" },
      { key: "status", label: "Status", render: (b) => badge(b.status, b.status === "IN_ZONE" ? "pos" : b.status === "MITIGATED" ? "neg" : "warn") },
      { key: "zone", label: "Zone", render: (b) => `${fmtNum(b.zone_low)} – ${fmtNum(b.zone_high)}` },
      { key: "distance_pct", label: "Dist %", num: true, render: (b) => (b.distance_pct == null ? "—" : `${fmtNum(b.distance_pct, 2)}%`) },
      { key: "invalidation_level", label: "Invalidation", num: true, render: (b) => fmtNum(b.invalidation_level ?? b.invalidation) },
    ], myBlocks, { empty: `No active or recent order blocks detected for ${symbol}.` }));
}

async function tabAiReviews(body, latestDecision) {
  const runsRes = await safeRead("research/sessions", { refresh: true });
  const mine = (runsRes.data?.history || []).filter((r) => r.symbol === symbol).slice(0, 10);
  let finding = null;
  let findingRun = null;
  const candidateRuns = mine.filter((r) => r.state === "COMPLETED" || r.state === "PARTIAL").slice(0, 2);
  for (const run of (candidateRuns.length ? candidateRuns : mine.slice(0, 1))) {
    const fRes = await safeRead(`research/sessions/${encodeURIComponent(run.id)}/findings/${encodeURIComponent(symbol)}`, { refresh: true });
    if (!fRes.error && fRes.data?.reports?.length) {
      finding = fRes.data;
      findingRun = run;
      break;
    }
  }
  const decTs = latestDecision?.created_at ? Date.parse(latestDecision.created_at) / 1000 : 0;
  const runTs = Number(findingRun?.completed || findingRun?.created || 0);
  const useFinding = !!(finding?.reports?.length && (!latestDecision?.reports?.length || runTs >= decTs));
  const reports = useFinding ? finding.reports : (latestDecision?.reports || []);
  const srcNote = useFinding
    ? `Showing findings from run ${String(findingRun.id).slice(0, 8)} (${findingRun.state}, ${fmtTime(runTs)} IST).`
    : latestDecision?.reports?.length
      ? `Showing decision #${latestDecision.id} (${fmtTime(latestDecision.created_at)} IST).`
      : null;

  body.replaceChildren(...[
    h("p", { class: "rt-note" },
      "Latest 5-specialist synthesis for ", h("strong", {}, symbol), ". Complete historical decision logs and compliance holds live in ",
      h("a", { href: "#activity", style: "color:var(--accent)" }, "Activity"), "."),
    srcNote ? h("p", { class: "air-muted" }, srcNote) : null,
    h("h3", { class: "air-sec-h" }, "Five Specialist Reviews & Main Brain"),
    reports.length ? table([
      { key: "agent", label: "Specialist" },
      { key: "verdict", label: "Verdict", render: (r) => h("span", {}, badge(r.verdict, r.verdict === "BUY" ? "pos" : r.verdict === "REJECT" ? "neg" : "warn"), r.state && r.state !== "COMPLETE" && r.state !== r.verdict ? h("small", { class: "air-muted", style: "display:block" }, r.state) : null) },
      { key: "rationale", label: "Rationale / Conflicts", render: (r) => {
        const checked = Array.isArray(r.objections_checked) && r.objections_checked.length
          ? r.objections_checked
          : (Array.isArray(r.gate?.objections_checked) ? r.gate.objections_checked : []);
        const unresolved = Array.isArray(r.unresolved_risks) && r.unresolved_risks.length
          ? r.unresolved_risks
          : (Array.isArray(r.gate?.unresolved_risks) ? r.gate.unresolved_risks : []);
        return h("span", {}, r.rationale || "—", prov("AI"),
          (r.objections || []).length ? h("small", { class: "air-muted", style: "display:block" }, `Objections: ${r.objections.join("; ")}`) : null,
          checked.length ? h("small", { class: "air-muted", style: "display:block" }, `Objections checked: ${checked.join("; ")}`) : null,
          unresolved.length ? h("small", { class: "air-neg", style: "display:block" }, `Unresolved risks: ${unresolved.join("; ")}`) : null);
      } },
      { key: "source", label: "Source / Model", render: (r) => [r.provider, r.model].filter(Boolean).join(" / ") || r.source || "—" },
    ], reports) : stateMsg("empty", `No 5-specialist decision on record for ${symbol} yet. Use Analyse to queue one.`),
    h("h3", { class: "air-sec-h" }, "Recent Research Runs"),
    table([
      { key: "id", label: "Run" },
      { key: "state", label: "State", render: (r) => badge(r.state) },
      { key: "mode", label: "Mode" },
      { key: "created", label: "Started", render: (r) => fmtTime(r.created) },
    ], mine, { empty: `No research runs for ${symbol} yet.` }),
  ].filter(Boolean));
}

function activeTab() {
  const raw = subview("technical");
  return VIEWS.some(([v]) => v === raw) ? raw : TAB_ALIAS[raw] || "technical";
}

async function render(root, force = false) {
  const tab = activeTab();
  const key = `${symbol}|${tab}`;
  if (!force && key === lastKey && Date.now() - lastAt < 500) return;
  lastKey = key;
  lastAt = Date.now();

  let analysis = null;
  let latestDecision = null;
  if (symbol && SYMBOL_RE.test(symbol)) {
    const [aRes, dRes] = await Promise.all([
      safeRead(`buddy-analysis/${encodeURIComponent(symbol)}`),
      safeRead("decision-centre/list"),
    ]);
    if (!aRes.error) analysis = aRes.data;
    if (!dRes.error && Array.isArray(dRes.data)) {
      latestDecision = dRes.data.find((d) => String(d.symbol || "").toUpperCase() === symbol) || null;
    }
  }
  const vInfo = computeVerdict(analysis, latestDecision);

  const chartHost = h("div", { class: "air-chart-box" }, stateMsg("loading", "Loading candles…"));
  const ivSel = h("select", { "aria-label": "Chart interval", onchange: (e) => { chartInterval = e.target.value; mountPriceChart(chartHost); } },
    ["1m", "5m", "15m", "30m", "1d"].map((iv) => h("option", { value: iv, selected: iv === chartInterval ? "" : null }, iv)));
  const smaChk = h("input", { type: "checkbox", checked: chartShowSma ? "" : null, onchange: (e) => { chartShowSma = e.target.checked; mountPriceChart(chartHost); } });
  const volChk = h("input", { type: "checkbox", checked: chartShowVol ? "" : null, onchange: (e) => { chartShowVol = e.target.checked; mountPriceChart(chartHost); } });

  const gateBox = h("div", { id: "rt-gate" });
  const mcpRefBox = h("div", { id: "rt-nse-mcp-ref", class: "air-muted" });
  const tabBody = h("div", { class: "rt-view" }, stateMsg("loading", "Loading…"));

  const hero = symbol && SYMBOL_RE.test(symbol) ? h("div", { class: "air-hero" },
    panel(`${symbol} · Price & Volume`, h("div", {},
      chartHost,
      h("details", { class: "air-advanced" },
        h("summary", {}, "Advanced Chart"),
        h("div", { class: "air-adv-row" },
          h("label", { class: "air-field" }, "Interval", ivSel),
          h("label", { class: "hsd-check" }, smaChk, "SMA 20"),
          h("label", { class: "hsd-check" }, volChk, "Volume"))))),
    buildVerdictCard(analysis, latestDecision, vInfo, gateBox)) : stateMsg("empty", "Select an instrument from Discover, Global Search (Ctrl+K), or enter a symbol above.");

  root.replaceChildren(
    buildHeader(root, analysis, vInfo),
    mcpRefBox,
    hero,
    tabs("ai-research", VIEWS, tab),
    symbol && SYMBOL_RE.test(symbol) ? panel(`${symbol} · ${VIEWS.find((v) => v[0] === tab)?.[1] ?? tab}`, tabBody) : "",
    h("p", { class: "rt-legend" }, "Provenance: ", Object.entries(PROV).map(([k, v]) => h("span", {}, prov(k), ` ${v} `))),
  );

  if (!symbol || !SYMBOL_RE.test(symbol)) return;
  mountPriceChart(chartHost);
  mountGatePanel(gateBox, symbol).catch(() => {});
  const pObj = analysis?.price;
  const pSrc = pObj?.state === "ok" ? String(pObj.source || "") : "UNAVAILABLE";
  if (!symbol.startsWith("BSE:") && (!pObj || pObj.state !== "ok" || /STALE|UNAVAILABLE/i.test(pSrc))) {
    safeRead(`nse-mcp/quote/${encodeURIComponent(symbol)}`).then(({ data }) => {
      const stk = data?.data?.stock;
      if (!stk || !mcpRefBox.isConnected) return;
      const ltp = Number(stk.lastTradedPrice);
      const chg = Number(stk.perChange);
      const h52 = Number(stk.fiftyTwoWeekHigh);
      const l52 = Number(stk.fiftyTwoWeekLow);
      if (!(ltp > 0)) return;
      const bits = [
        `NSE MCP (Delayed): ${fmtMoney(ltp)}`,
        Number.isFinite(chg) ? `(${fmtPct(chg)})` : null,
        (h52 > 0 && l52 > 0) ? `· 52W ${fmtMoney(l52)}–${fmtMoney(h52)}` : null,
        stk.latestTimestamp ? `· ${stk.latestTimestamp} IST` : null,
        "· Reference only — Upstox live feed required for BUY",
      ].filter(Boolean);
      mcpRefBox.replaceChildren(h("p", { class: "mission-note", "data-testid": "nse-mcp-delayed-ref" },
        badge("NSE_MCP_DELAYED", "info"), " ", bits.join(" ")));
    }).catch(() => {});
  }

  try {
    if (tab === "technical") await tabTechnical(tabBody);
    else if (tab === "fundamental") await tabFundamental(tabBody);
    else if (tab === "news-events") await tabNewsEvents(tabBody);
    else if (tab === "order-flow") await tabOrderFlow(tabBody);
    else if (tab === "ai-reviews") await tabAiReviews(tabBody, latestDecision);
  } catch (error) {
    tabBody.replaceChildren(stateMsg("error", error.message));
  }
}

const follow = (next) => {
  next = String(next || "").toUpperCase();
  if (!next || next === symbol) return;
  symbol = next;
  if (document.documentElement.dataset.nexusWorkspace === "ai-research") {
    render(document.getElementById("ws-ai-research"), true);
  }
};
window.addEventListener("nexus:instrument", ({ detail }) => follow(detail));
NexusStore.subscribe("symbol", follow);
onView("ai-research", (root) => {
  symbol = NexusStore.get("symbol") || symbol;
  return render(root);
});
