import { indicators } from "./chart-indicators.js";

import { displayLabel, registerInstruments } from "./instrument-utils.js";
import { NexusStore, read } from "./nexus-store.js";

const $ = (id) => document.getElementById(id);
const all = (selector) => [...document.querySelectorAll(selector)];
const moneyFormat = new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR" });
const money = (value) => Number.isFinite(value) ? moneyFormat.format(value) : "—";
const percent = (value) => Number.isFinite(value) ? (value > 0 ? "+" : "") + value.toFixed(2) + "%" : "—";
const clockFormat = new Intl.DateTimeFormat("en-IN", { timeZone: "Asia/Kolkata", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
const dateFormat = new Intl.DateTimeFormat("en-IN", { timeZone: "Asia/Kolkata", dateStyle: "medium", timeStyle: "short" });
const chartDateFormat = new Intl.DateTimeFormat("en-IN", { timeZone: "Asia/Kolkata", month: "short", day: "numeric" });
const marketDate = new Intl.DateTimeFormat("sv-SE", { timeZone: "Asia/Kolkata", year: "numeric", month: "2-digit", day: "2-digit" });
const stamp = (value) => value ? dateFormat.format(new Date(value)) : "—";
const node = (tag, content, className) => {
  const element = document.createElement(tag);
  if (content !== undefined) element.textContent = content;
  if (className) element.className = className;
  return element;
};
const button = (label, handler) => {
  const element = node("button", label);
  element.type = "button";
  element.addEventListener("click", handler);
  return element;
};
const empty = (message) => node("p", message, "empty");
const signed = (element, value) => {
  element.classList.toggle("up", value > 0);
  element.classList.toggle("down", value < 0);
};
const text = (id, value) => { const el = $(id); if (el) el.textContent = value; };
// Ticket outcome line: kind drives styling only; the message is always the backend's own text.
const ticketNote = (value, kind) => { const el = $("ticket-message"); if (!el) return; el.textContent = value; if (value && kind) el.dataset.kind = kind; else delete el.dataset.kind; };
const setPressed = (element, active) => element.setAttribute("aria-pressed", String(active));
const states = { command: "Trading desk", chart: "Trading", scanner: "Trading", portfolio: "Trading", holdings: "Trading", intelligence: "Intelligence",
  "market-research": "Research", investment: "Research", buddy: "Research",
  live: "Intelligence", monitor: "Session monitor",
  "intelligence-settings": "Configuration", agents: "Intelligence", research: "Research", engine: "Operations",
  providers: "Configuration", "ai-router": "Configuration", upstox: "Configuration", risk: "Operations", system: "Operations", settings: "Operations",
  session: "Trading", recovery: "Operations", usage: "Operations", missing: "Workspace" };
const nav = all("#rail a, #header-settings");
const state = {
  rows: [], decisions: [], events: [], data: null, symbol: "", page: "command", tab: "positions",
  sort: "momentum_score", direction: -1, chart: null, chartBars: [], preferences: null,
};
let toastTimeout;
function toast(message) {
  text("toast", message);
  $("toast").hidden = false;
  clearTimeout(toastTimeout);
  toastTimeout = setTimeout(() => { $("toast").hidden = true; }, 4500);
}

async function api(path, method = "GET", body, signal) {
  const request = { method, cache: "no-store", signal };
  if (body !== undefined) {
    request.headers = { "Content-Type": "application/json" };
    request.body = JSON.stringify(body);
  }
  const response = await fetch("/api/" + path, request);
  if (response.ok) return response.json();
  const payload = await response.json().catch(() => ({}));
  const detail = payload.detail;
  const error = new Error(typeof detail === "string" ? detail : Array.isArray(detail)
    ? detail.map((item) => item.loc.at(-1) + ": " + item.msg).join("; ")
    : "Request failed (" + response.status + ")");
  error.status = response.status;
  error.detail = detail;
  throw error;
}

function makeTable(headers, rows) {
  const table = node("table");
  const header = node("tr");
  headers.forEach((label) => {
    const heading = node("th", label);
    heading.scope = "col";
    header.append(heading);
  });
  const head = node("thead");
  head.append(header);
  const body = node("tbody");
  for (const cells of rows) {
    const row = node("tr");
    for (const value of cells) row.append(node("td", value));
    body.append(row);
  }
  table.append(head, body);
  return table;
}

function definitions(id, values) {
  $(id).replaceChildren(...values.flatMap(([label, value]) => [node("span", label), node("strong", value)]));
}

function visibleRows() {
  const filter = $("watch-search").value.toLowerCase().trim();
  const key = state.sort;
  return state.rows.filter((row) => (row.symbol + " " + row.name).toLowerCase().includes(filter))
    .sort((left, right) => {
      if (left[key] == null) return right[key] == null ? 0 : 1;
      if (right[key] == null) return -1;
      return state.direction * (typeof left[key] === "number" ? left[key] - right[key] : left[key].localeCompare(right[key]));
    });
}

const WATCH_PAGE = 40;
function renderWatch() {
  const rows = visibleRows();
  text("coverage", rows.length + " / " + state.rows.length + " symbols");
  $("watch-export").disabled = rows.length === 0;
  for (const control of all("[data-sort]")) {
    const sort = control.dataset.sort;
    const label = { symbol: "Symbol", price: "LTP", change_pct: "Chg %", momentum_score: "Score" }[sort];
    control.textContent = label + (sort === state.sort ? (state.direction > 0 ? " ↑" : " ↓") : "");
    control.parentElement.setAttribute("aria-sort", sort === state.sort ? (state.direction > 0 ? "ascending" : "descending") : "none");
  }
  const body = $("watch-rows");
  body.replaceChildren();
  const totalPages = Math.max(1, Math.ceil(rows.length / WATCH_PAGE));
  state.watchPage = Math.max(0, Math.min(state.watchPage || 0, totalPages - 1));
  text("watch-page", (state.watchPage + 1) + " / " + totalPages);
  $("watch-prev").disabled = state.watchPage === 0;
  $("watch-next").disabled = state.watchPage + 1 >= totalPages;
  for (const item of rows.slice(state.watchPage * WATCH_PAGE, (state.watchPage + 1) * WATCH_PAGE)) {
    const row = node("tr");
    row.classList.toggle("selected", item.symbol === state.symbol);
    if (item.symbol === state.symbol) row.setAttribute("aria-current", "true");
    const cell = node("td");
    const select = button(displayLabel(item.symbol, item.exchange), () => selectSymbol(item.symbol));
    select.className = "symbol-button";
    select.title = item.name + (item.source ? " · " + item.source : "");
    cell.append(select);
    const change = node("td", percent(item.change_pct));
    signed(change, item.change_pct);
    row.append(cell, node("td", money(item.price)), change, node("td", item.momentum_score?.toFixed(1) ?? "—"));
    body.append(row);
  }
  if (!rows.length) {
    const row = node("tr");
    const cell = node("td", "No matching instruments");
    cell.colSpan = 4;
    row.append(cell);
    body.append(row);
  }
}

function updateSymbolQuote(symbol) {
  const quote = state.rows.find((row) => row.symbol === symbol);
  const recorded = state.recordedQuote?.symbol === symbol ? state.recordedQuote : null;
  text("instrument", displayLabel(symbol, quote?.exchange));
  text("company", quote?.name ?? recorded?.name ?? "");
  text("price", money(quote?.source === "LIVE" ? quote.price : recorded?.price ?? quote?.price));
  const observed = quote?.source === "LIVE" ? quote.trade_time : recorded?.observed_at ?? quote?.trade_time;
  text("quote-time", observed ? `${quote?.source === "LIVE" ? "Live trade" : "Last recorded trade"} · ${stamp(observed * 1000)} IST` : "");
  text("change", percent(quote?.change_pct));
  signed($("change"), quote?.change_pct);
  text("relative-volume", quote?.volume_ratio == null ? "—" : quote.volume_ratio.toFixed(1) + "×");
  text("sector", quote?.sector ?? "—");
  text("ticket-symbol", displayLabel(symbol, quote?.exchange));
  text("review-symbol", displayLabel(symbol, quote?.exchange));
  $("review-watchlist-link").href = `/?watch=${encodeURIComponent(symbol)}#investment`;
  $("analyse").disabled = !symbol;
}

function setRows(rows) {
  registerInstruments(rows);
  const oldSymbols = state.rows.map((row) => row.symbol).sort().join("|");
  const newSymbols = rows.map((row) => row.symbol).sort().join("|");
  state.rows = rows;
  if (oldSymbols !== newSymbols) {
    const values = [...new Set([...rows.map((row) => row.symbol), state.symbol, $("backtest-symbol").value].filter(Boolean))];
    const priorBt = $("backtest-symbol").value || state.symbol;
    $("backtest-symbol").replaceChildren(...values.map((value) => node("option", value)));
    if (values.includes(priorBt)) $("backtest-symbol").value = priorBt;
    renderSymbolPicker();
  }
  if (rows.length && !state.symbol) selectSymbol(rows[0].symbol, { prioritize: false });
  else updateSymbolQuote(state.symbol);
  renderWatch();
}

function renderSymbolPicker() {
  const list = $("symbol-picker-list");
  if (!list) return;
  const q = ($("symbol-picker-input")?.value || "").trim().toLowerCase();
  const matched = state.rows.filter((row) =>
    !q || (row.symbol + " " + (row.name || "")).toLowerCase().includes(q)
  );
  const visible = matched.slice(0, 35);
  list.replaceChildren(...(visible.length ? visible.map((row) => {
    const btn = button("", () => {
      selectSymbol(row.symbol);
      $("symbol-picker-menu").hidden = true;
      $("symbol-picker-btn").setAttribute("aria-expanded", "false");
    });
    btn.setAttribute("role", "option");
    btn.setAttribute("aria-selected", String(row.symbol === state.symbol));
    btn.append(node("strong", displayLabel(row.symbol, row.exchange)), node("small", (row.name || "").slice(0, 26)));
    return btn;
  }) : [empty("No matching instruments")]));
  if (matched.length > 35) {
    list.append(node("small", `Showing 35 of ${matched.length} — type to filter`, "empty"));
  }
}

function selectSymbol(symbol, { prioritize = true } = {}) {
  if (!symbol) return;
  const changed = state.symbol !== symbol;
  if (state.replay && symbol !== state.symbol) endReplay();
  state.symbol = symbol;
  window.NexusStore?.set("symbol", symbol);
  if (prioritize && changed && state.data?.quote_source !== "SIMULATED") api("discovery/focus", "POST", { symbol }).catch(() => {});
  state.externalSymbol = state.rows.some((row) => row.symbol === symbol) ? null : symbol;
  $("symbol-select").value = symbol;
  if ($("symbol-picker-btn")) $("symbol-picker-btn").textContent = displayLabel(symbol) + " ▾";
  if ([...$("backtest-symbol").options].some((item) => item.value === symbol)) $("backtest-symbol").value = symbol;
  updateSymbolQuote(symbol);
  text("marker-status", "");
  ticketNote("");
  showDecision(state.decisions.find((decision) => decision.symbol === symbol));
  renderWatch();
  renderSymbolPicker();
  renderTicket();
  loadChart().catch((error) => toast(error.message));
  if (state.page === "chart") window.dispatchEvent(new CustomEvent("nexus:instrument", { detail: symbol }));
}

const css = (key) => getComputedStyle(document.documentElement).getPropertyValue(key).trim();
const chartColors = () => ({
  layout: { background: { color: css("--panel") }, textColor: css("--muted") },
  grid: { vertLines: { color: css("--line") }, horzLines: { color: css("--line") } },
  rightPriceScale: { borderColor: css("--line") },
  timeScale: { borderColor: css("--line"), timeVisible: true, secondsVisible: false,
    tickMarkFormatter: (time, type) => type <= 2 || state.chartCalendar ? chartDateFormat.format(new Date(time * 1000)) : clockFormat.format(new Date(time * 1000)).slice(0, 5) },
  localization: { locale: "en-IN", timeFormatter: (time) => stamp(time * 1000) },
});

function initialiseChart() {
  if (!window.LightweightCharts) throw new Error("Chart library unavailable. Run npm ci and refresh.");
  state.chart = LightweightCharts.createChart($("chart"), { autoSize: true, ...chartColors() });
  state.chart.subscribeCrosshairMove(({ time }) => {
    const bar = state.chartBars.find((item) => item.time === time) || state.chartBars.at(-1);
    if (bar) displayOHLC(bar);
    const events = state.markersByBar?.get(time) || [];
    $("chart-event-tooltip").hidden = !events.length;
    if (events.length) text("chart-event-tooltip", events.map((event) =>
      `${event.date_only ? marketDate.format(new Date(event.time * 1000)) : stamp(event.time * 1000)} IST · ${event.tooltip}`).join(" · "));
  });
}

function displayOHLC(bar) {
  text("ohlc", ["open", "high", "low", "close"].map((key) => key[0].toUpperCase() + " " + bar[key].toFixed(2)).join("  "));
}

let chartRequest = 0;
function clearChart(reason) {
  state.series?.forEach((series) => state.chart.removeSeries(series));
  state.series = [];
  state.chartBars = [];
  text("ohlc", "—");
  text("candle-source", reason);
}
let chartController;
async function loadChart() {
  if (!state.chart || !state.preferences || !["command", "chart"].includes(state.page)) return;
  if (state.replay) { paintReplay(); return; }
  const generation = ++chartRequest;
  chartController?.abort();
  const controller = new AbortController();
  chartController = controller;
  const values = state.preferences;
  let result;
  const markerSymbol = state.symbol;
  const query = new URLSearchParams({ interval: values.interval });
  if (state.chartCustom) for (const [key, value] of Object.entries(state.chartCustom)) query.set(key, value);
  else if ($("chart-period").value !== "1D" && $("chart-period").value !== "custom") query.set("period", $("chart-period").value);
  const chartKey = state.symbol + "?" + query;
  if (state.chartDataKey !== chartKey) text("candle-source", "Loading candles…");
  try {
    const [candles, markers] = await Promise.all([
      api("candles/" + encodeURIComponent(markerSymbol) + "?" + query, "GET", undefined, controller.signal),
      api("candles/" + encodeURIComponent(markerSymbol) + "/markers", "GET", undefined, controller.signal).catch(() => []),
    ]);
    result = candles;
    if (generation === chartRequest) { state.chartEvents = markers; state.chartEventSymbol = markerSymbol; }
  } catch (error) {
    if (!controller.signal.aborted && generation === chartRequest) clearChart(error.message);
    return;
  }
  if (controller.signal.aborted || generation !== chartRequest) return;
  const { candles: bars, source } = result;
  if (!bars.length) { clearChart("No Upstox candles for the selected dates"); return; }
  const preserve = state.chartDataKey === chartKey && state.chartBars.length > 0;
  state.chartDataKey = chartKey;
  state.chartCalendar = /(?:d|w|mo)$/.test(result.interval);
  state.chartResolution = result.interval;
  const description = source === "SIMULATED" ? "Simulation fixture" : source === "HISTORICAL" ? "Upstox historical" : "Upstox intraday";
  const study = $("chart-study").value;
  const suffix = study === "VWAP" && state.chartCalendar ? " · VWAP requires intraday volume" : "";
  const from = chartDateFormat.format(new Date(bars[0].time * 1000));
  const to = chartDateFormat.format(new Date(bars.at(-1).time * 1000));
  text("candle-source", `${description} · ${result.interval} · ${from === to ? to : from + " – " + to} · IST${suffix}`);
  drawChart(bars, values, preserve);
}

function refreshChartMarkers() {
  const bars = state.chartBars;
  if (!state.markerPlugin || !bars.length) return;
  const selected = new Set([
    ...($("marker-fills").checked ? ["buy", "sell"] : []),
    ...($("marker-results").checked ? ["result"] : []),
    ...($("marker-actions").checked ? ["dividend", "split", "bonus"] : []),
  ]);
  const events = state.chartEventSymbol === state.symbol ? state.chartEvents : [];
  const last = bars.at(-1).time;
  const resolution = state.chartResolution || "5m";
  const width = state.chartCalendar ? (resolution === "1w" ? 7 : resolution === "1mo" ? 32 : 1) * 86400
    : parseInt(resolution, 10) * (resolution.endsWith("h") ? 3600 : 60);
  const markers = [];
  const byBar = new Map();
  const firstBarByDay = new Map();
  if (events?.some((item) => item.date_only)) {
    for (const bar of bars) {
      const day = marketDate.format(new Date(bar.time * 1000));
      if (!firstBarByDay.has(day)) firstBarByDay.set(day, bar.time);
    }
  }
  for (const event of events || []) {
    if (!selected.has(event.type) || event.time >= last + width || state.replay && event.time > last) continue;
    let time = event.date_only ? firstBarByDay.get(marketDate.format(new Date(event.time * 1000))) : null;
    if (time == null) {
      if (event.time < bars[0].time || (event.date_only && !["1w", "1mo"].includes(resolution))) continue;
      let low = 0, high = bars.length;
      while (low < high) {
        const mid = Math.floor((low + high) / 2);
        if (bars[mid].time <= event.time) low = mid + 1;
        else high = mid;
      }
      time = bars[low - 1].time;
      if (event.time - time >= width) continue;
    }
    markers.push({ time, position: event.type === "buy" ? "belowBar" : "aboveBar", color: event.color,
      shape: event.type === "buy" ? "arrowUp" : event.type === "sell" ? "arrowDown" : "circle", text: event.label });
    if (!byBar.has(time)) byBar.set(time, []);
    byBar.get(time).push(event);
  }
  state.markersByBar = byBar;
  $("chart-event-tooltip").hidden = true;
  state.markerPlugin.setMarkers(markers);
}

for (const id of ["marker-fills", "marker-results", "marker-actions"]) $(id).addEventListener("change", refreshChartMarkers);

$("marker-refresh").addEventListener("click", async () => {
  const symbol = state.symbol;
  $("marker-refresh").disabled = true;
  text("marker-status", "Loading…");
  try {
    const markers = await api(`candles/${encodeURIComponent(symbol)}/markers/refresh`, "POST");
    if (state.symbol !== symbol) return;
    state.chartEvents = markers;
    state.chartEventSymbol = symbol;
    refreshChartMarkers();
    text("marker-status", "Corporate actions refreshed");
  } catch (error) {
    if (state.symbol === symbol) text("marker-status", error.message);
  } finally { $("marker-refresh").disabled = false; }
});

function drawChart(bars, values, preserve = false) {
  state.chartBars = bars;
  const chart = state.chart;
  const visible = preserve && chart.timeScale().getVisibleLogicalRange();
  state.series?.forEach((series) => chart.removeSeries(series));
  state.series = [];
  chart.applyOptions(chartColors());
  const types = { candles: LightweightCharts.CandlestickSeries, bars: LightweightCharts.BarSeries,
    line: LightweightCharts.LineSeries, area: LightweightCharts.AreaSeries };
  const upColor = css("--positive");
  const downColor = css("--negative");
  const accent = css("--accent");
  const kind = values.chart_type;
  const isLine = kind === "line" || kind === "area";
  const style = isLine ? { color: accent, lineColor: accent, topColor: accent + "55", bottomColor: accent + "08", lineWidth: 2 }
    : { upColor, downColor, borderVisible: false, wickUpColor: upColor, wickDownColor: downColor };
  const series = chart.addSeries(types[kind], style);
  series.setData(isLine ? bars.map(({ time, close }) => ({ time, value: close })) : bars);
  state.markerPlugin = LightweightCharts.createSeriesMarkers(series);
  refreshChartMarkers();
  state.series.push(series);
  if (values.volume) {
    const volume = chart.addSeries(LightweightCharts.HistogramSeries, { priceScaleId: "volume", priceFormat: { type: "volume" }, priceLineVisible: false, lastValueVisible: false });
    volume.priceScale().applyOptions({ scaleMargins: { top: .83, bottom: 0 } });
    volume.setData(bars.map((bar) => ({ time: bar.time, value: bar.volume, color: (bar.close >= bar.open ? upColor : downColor) + "66" })));
    state.series.push(volume);
  }
  if (values.sma) {
    const average = chart.addSeries(LightweightCharts.LineSeries, { color: css("--warning"), lineWidth: 1, priceLineVisible: false });
    average.setData(bars.slice(19).map((bar, index) => ({
      time: bar.time, value: bars.slice(index, index + 20).reduce((sum, item) => sum + item.close, 0) / 20,
    })));
    state.series.push(average);
  }
  const studies = indicators(bars, $("chart-study").value, !state.chartCalendar);
  for (const study of studies) {
    if (!study.values.length) continue;
    const overlay = chart.addSeries(LightweightCharts.LineSeries,
      { color: study.color, lineWidth: 1, priceLineVisible: false }, study.pane || 0);
    overlay.setData(study.values);
    state.series.push(overlay);
  }
  if (studies.some((study) => study.pane && study.values.length)) chart.panes()[1]?.setHeight(78);
  chart.priceScale("right").applyOptions({ scaleMargins: { top: .08, bottom: values.volume ? .22 : .08 } });
  if (visible) chart.timeScale().setVisibleLogicalRange(visible);
  else chart.timeScale().fitContent();
  displayOHLC(bars.at(-1));
}

function pauseReplay() {
  clearInterval(state.replayTimer);
  state.replayTimer = null;
  text("replay-play", "Play");
}
function endReplay() {
  pauseReplay();
  state.replay = null;
  for (const id of ["replay-next", "replay-play", "replay-stop"]) $(id).disabled = true;
  text("replay-status", "Replay bars never price the paper ticket.");
  renderTicket();
}
function paintReplay() {
  const replay = state.replay;
  if (!replay || !state.chart) return;
  const { bars, end } = replay;
  drawChart(bars.slice(0, end), state.preferences);
  const status = "HISTORICAL REPLAY · " + end + " / " + bars.length + " bars · " + stamp(bars[end - 1].time * 1000);
  text("replay-status", status);
  text("candle-source", status);
  if (end === bars.length) pauseReplay();
  $("replay-next").disabled = $("replay-play").disabled = end === bars.length;
}
function nextReplayBar() {
  if (state.replay && state.replay.end < state.replay.bars.length) {
    state.replay.end++;
    paintReplay();
  }
}
$("replay-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  pauseReplay();
  const symbol = state.symbol;
  const interval = state.preferences.interval;
  const query = new URLSearchParams({ interval, start: $("replay-start").value, end: $("replay-end").value });
  try {
    const result = await api("candles/" + encodeURIComponent(symbol) + "?" + query);
    if (state.symbol !== symbol) return;
    if (!result.candles.length) throw new Error("Upstox returned no candles for the chosen dates.");
    chartRequest++;
    state.replay = { bars: result.candles, end: 1 };
    $("replay-stop").disabled = false;
    paintReplay();
    renderTicket();
  } catch (error) { text("replay-status", error.message); }
});
$("replay-next").addEventListener("click", nextReplayBar);
$("replay-play").addEventListener("click", () => {
  if (state.replayTimer) { pauseReplay(); return; }
  state.replayTimer = setInterval(nextReplayBar, 650);
  text("replay-play", "Pause");
});
$("replay-stop").addEventListener("click", () => {
  endReplay();
  loadChart().catch((error) => toast(error.message));
});

function renderRecords() {
  const data = state.data;
  if (!data) return;
  const isPositions = state.tab === "positions";
  setPressed($("positions-tab"), isPositions);
  setPressed($("orders-tab"), !isPositions);
  const rows = isPositions ? data.positions.map((position) => {
    const price = position.mark;
    return [displayLabel(position.symbol), position.quantity, money(position.average_price), money(price),
      money(price == null ? null : (price - position.average_price) * position.quantity)];
  }) : data.orders.map((order) => {
    const sizing = order.sizing;
    const basis = sizing ? `${sizing.quantity} × ${money(sizing.entry_paise / 100)} · stop ${money(sizing.stop_paise / 100)} · stop risk ${money(sizing.estimated_stop_loss_paise / 100)}` : "—";
    return [displayLabel(order.symbol), order.side, order.quantity, money(order.price), money(order.fee), order.status, stamp(order.created_at), basis];
  });
  const columns = isPositions ? ["Symbol", "Quantity", "Avg cost", "Mark", "Unrealised*"] : ["Symbol", "Side", "Qty", "Fill", "Fee", "Status", "Time IST", "Risk sizing"];
  $("records").replaceChildren(rows.length ? makeTable(columns, rows)
    : empty(isPositions ? "No open paper positions." : "No paper fills recorded."));
  if (isPositions && rows.length) $("records").append(node("div", "* Mark-to-market before charges.", "empty"));
}

function renderTicket() {
  if (!$("ticket") || !$("side")) return;
  const data = state.data;
  const qty = $("quantity").valueAsNumber;
  const quote = data?.quotes[state.symbol];
  const isBuy = $("side").value === "BUY";
  const permissions = data?.manual_orders;
  $("paper-plan-fields").hidden = !permissions || !isBuy;
  const authorized = !permissions || (permissions[isBuy ? "buy" : "sell"] &&
    (!permissions.symbols.length || permissions.symbols.includes(state.symbol)) && Date.now() < permissions.cutoff * 1000);
  $("ticket-permissions").hidden = authorized;
  if (!quote || (quote.source && quote.source !== "LIVE") || !Number.isInteger(qty) || qty < 1 || qty > 10000) {
    text("fee", "—");
    text("notional", "—");
    $("submit-order").disabled = true;
    return;
  }
  const gross = quote.price * qty;
  const fee = Math.round(gross * data.fee_rate * 100) / 100;
  const legacy = data.manual_orders == null;
  text("fee", legacy ? money(fee) : "Calculate on review");
  text("notional", legacy ? money(isBuy ? gross + fee : gross - fee) : "—");
  $("submit-order").disabled = (data.emergency_stop && isBuy) || !state.connected || !!state.replay || !authorized || !!state.orderReview;
}

function renderAccount(data) {
  state.data = data;
  definitions("paper-performance-costs", [["Realized before charges", money(data.realized_before_charges_paise == null ? null : data.realized_before_charges_paise / 100)],
    ["Recorded transaction charges", money(data.total_fees_paise == null ? null : data.total_fees_paise / 100)],
    ["Realized after charges", money(data.realized_net_paise == null ? null : data.realized_net_paise / 100)]]);
  text("equity", money(data.equity));
  text("cash", money(data.cash));
  text("exposure", money(data.market_value));
  text("position-count", data.positions.length);
  const pnl = data.equity == null ? null : Math.round((data.equity - data.starting_capital) * 100) / 100;
  text("pnl", money(pnl));
  signed($("pnl"), pnl);
  $("emergency").disabled = !state.connected || state.stopPending;
  text("emergency", data.emergency_stop ? "Resume orders" : "Emergency stop");
  definitions("risk-details", [
    ["Paper execution", data.emergency_stop ? "Paused" : "Available"],
    ["Per-order buy cap including fees", money(data.buy_cap)],
    ["Available cash", money(data.available_cash_paise == null ? data.cash : data.available_cash_paise / 100)],
    ["Cash reserved for rotation", money((data.reserved_cash_paise || 0) / 100)],
    ["Sell quantity", "Covered holdings only"],
    ["Market price source", data.quote_source],
    ["Autonomous entry consensus", "Requires all five approvals"],
    ["Live route", "Disabled"],
  ]);
  const presentation = marketPresentation(data.market_session, data.quote_source);
  const origin = presentation.quote === "SIMULATED" ? "SIMULATED MARKET DATA" : "UPSTOX · " + presentation.quote;
  text("market-source", origin);
  const sourceWrap = $("header-source");
  if (sourceWrap) {
    sourceWrap.dataset.sourceTone = presentation.quote === "SIMULATED" ? "sim"
      : presentation.quote === "LIVE" ? "live"
      : /STALE|UNAVAILABLE|DISCONNECTED/.test(presentation.quote) ? "stale" : "hist";
  }
  text("feed-summary", origin);
  text("bottom-feed", "Upstox " + data.upstox_state.toLowerCase());
  renderMarketRibbon(data);
  const stats = data.breadth;
  text("breadth", stats.coverage ? stats.advancing + " ↑ / " + stats.declining + " ↓ / " + stats.unchanged + " flat"
    : data.quote_source === "SIMULATED" ? "Fixture universe" : "No fresh coverage");
  renderRecords();
  renderTicket();
}

function renderMarketRibbon(data) {
  const labelText = marketPresentation(data.market_session, data.quote_source).market;
  text("market-session", labelText);
  const topSession = $("top-session");
  if (topSession) {
    topSession.textContent = labelText;
    const u = labelText.toUpperCase();
    topSession.dataset.sessionTone = u.includes("SIMULAT") ? "sim"
      : (u.includes("CLOSING") || u.includes("PRE_OPEN") || u.includes("PRE-OPEN")) ? "closing"
      : (u.includes("OPEN") && !u.includes("CLOSED")) ? "open" : "closed";
  }
  for (const label of all("[data-index]")) {
    const tick = data.indices[label.dataset.index];
    const formatted = tick && Number.isFinite(Number(tick.price))
      ? Number(tick.price).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })
      : null;
    const quote = formatted ? formatted + (tick.source === "STALE" ? " · stale" : "") : "—";
    if (label.textContent !== quote) label.textContent = quote;
  }
}

function showDecision(decision) {
  const slot = $("decision-details");
  if (!decision) { slot.replaceChildren(empty("Run a review or choose a recorded decision.")); return; }
  const approved = decision.reports.filter((report) => report.verdict === "BUY").length;
  const summary = node("div", undefined, "decision-head");
  summary.append(node("strong", decision.symbol + " · " + decision.action),
    node("span", approved + "/5 approvals · " + decision.score.toFixed(1) + "/100", "chip"),
    node("small", "#" + decision.id + " · " + stamp(decision.created_at) + " IST"));
  slot.replaceChildren(summary);
  if (decision.created_at && !decision.reports.every((report) => report.source)) {
    slot.append(node("p", "Legacy record · created before the unanimous entry rule.", "empty"));
  }
  for (const report of decision.reports) {
    const entry = node("details", undefined, "agent-row");
    entry.append(node("summary", report.agent + " · " + report.verdict, report.verdict === "REJECT" ? "down" : ""),
      node("p", report.rationale), node("p", (report.source || "Source not recorded") + (report.duration_ms === undefined ? "" : " · " + report.duration_ms + " ms")));
    slot.append(entry);
  }
}

function renderDecisions() {
  const filter = $("decision-search").value.trim().toLowerCase();
  const rows = state.decisions.filter((item) => (item.symbol + " " + item.action + " " + item.id).toLowerCase().includes(filter));
  $("decisions").replaceChildren(...(rows.length ? rows.map((item) => {
    const control = button(displayLabel(item.symbol) + " · " + item.action, () => {
      if (state.symbol !== item.symbol) selectSymbol(item.symbol);
      showDecision(item);
    });
    control.append(node("small", "#" + item.id));
    return control;
  }) : [empty("No matching decisions.")]));
}

async function refreshDecisions() {
  const records = await api("decisions");
  const changed = records[0]?.id !== state.decisions[0]?.id;
  state.decisions = records;
  if (changed) renderDecisions();
}

function humanizeAuditEvent(item) {
  const d = item.detail || {};
  const name = item.event.replaceAll("_", " ");
  const parts = [];
  if (d.symbol) parts.push(displayLabel(d.symbol));
  if (d.session_id) parts.push(`session ${String(d.session_id).slice(0, 6)}`);
  if (d.fresh != null || d.attempted != null) parts.push(`${d.attempted ?? "—"} attempted · ${d.fresh ?? 0} fresh · ${d.stale ?? 0} stale`);
  if (d.decision) parts.push(`decision: ${d.decision}`);
  if (d.reason) parts.push(d.reason);
  if (d.order) parts.push(`order #${d.order}`);
  const summary = parts.length ? parts.join(" · ") : "Recorded";
  const wrap = node("div");
  wrap.append(node("span", summary));
  if (Object.keys(d).length) {
    const details = node("details", undefined, "audit-details");
    const pre = node("pre", JSON.stringify(d, null, 2));
    details.append(node("summary", "Technical details"), pre);
    wrap.append(details);
  }
  return [stamp(item.created_at), name[0].toUpperCase() + name.slice(1), wrap];
}

function renderEvents() {
  const query = $("activity-search").value.toLowerCase();
  const filtered = state.events.filter((item) => (item.event + " " + JSON.stringify(item.detail)).toLowerCase().includes(query));
  const table = node("table");
  const head = node("thead");
  const hrow = node("tr");
  for (const label of ["Time IST", "Event", "Summary"]) {
    const th = node("th", label);
    th.scope = "col";
    hrow.append(th);
  }
  head.append(hrow);
  const body = node("tbody");
  for (const item of filtered.slice(0, 120)) {
    const [t, ev, summaryEl] = humanizeAuditEvent(item);
    const tr = node("tr");
    tr.append(node("td", t), node("td", ev));
    const td = node("td");
    td.append(summaryEl);
    tr.append(td);
    body.append(tr);
  }
  table.append(head, body);
  $("activity").replaceChildren(filtered.length ? table : empty("No matching audit events."));
}

async function refreshSystem() {
  const [status, events, cache] = await Promise.all([api("system"), api("activity"), api("candles/cache-stats").catch(() => null)]);
  state.events = events;
  const evidenceRequests = (status.evidence_cache_hits ?? 0) + (status.evidence_cache_misses ?? 0);
  definitions("system-details", [
    ["Database", status.database],
    ["Database size", (status.database_bytes / 1024).toFixed(1) + " KiB"],
    ["Disk free", (status.disk_free_bytes / 1024 ** 3).toFixed(1) + " GiB"],
    ["Backend uptime", Math.floor(status.uptime_seconds / 60) + "m " + (status.uptime_seconds % 60) + "s"],
    [status.session_scanner ? "Trading-session worker" : "Fixture review", status.session_scanner || (status.scanner_enabled ? "Enabled" : "Disabled")],
    ["Last market-data scan (IST)", stamp(status.last_scan)],
    ["Last worker error", status.last_error || "None reported"],
    ["Completed candle cache", cache ? `${cache.total_bars.toLocaleString("en-IN")} bars · ${cache.total_instruments_cached.toLocaleString("en-IN")} instruments` : "Unavailable"],
    ["Persistent historical candle reuse", cache?.observed_date ? `${cache.cache_hit_rate_pct}% · ${cache.api_calls_saved} requests avoided · ${cache.observed_date} IST` : "No recorded historical cache requests"],
    ["Provider evidence cache lifetime", evidenceRequests ? `${status.evidence_cache_hits} hits / ${evidenceRequests} lookups` : "No recorded evidence lookups"],
    ["Validated research reports reused", status.review_cache_hits ?? "—"],
  ]);
  text("scanner-state", status.last_error ? "Scanner error" : status.session_scanner ?
    "Trading-session worker " + status.session_scanner.toLowerCase() : status.scanner_enabled ? "Fixture review enabled" : "Fixture review paused");
  if (state.page === "system") renderEvents();
}

const settingGroups = { Appearance: ["theme", "density"], Workspace: ["symbol", "interval", "chart_type", "volume", "sma"],
  "Background scanner": ["auto_scan", "scan_seconds", "minimum_score", "shortlist"] };
function pretty(key) { return key.replaceAll("_", " ").replace(/^./, (letter) => letter.toUpperCase()); }
function readSettings() {
  return Object.fromEntries(all("#settings-fields [name]").map((control) => [control.name, control.type === "checkbox"
    ? control.checked : control.type === "number" ? control.valueAsNumber : control.name === "symbol" ? control.value.trim().toUpperCase() : control.value]));
}
function settingsDirty() {
  return state.saved && Object.entries(readSettings()).some(([key, value]) => value !== state.saved[key]);
}
function renderSettings(values) {
  const groups = Object.entries(settingGroups).map(([name, keys]) => {
    const group = node("section", undefined, "setting-group");
    group.append(node("h3", name));
    for (const key of keys) {
      const field = state.schema[key];
      const row = node("label", undefined, "setting-row");
      const detail = node("span", pretty(key));
      detail.append(node("small", field.description));
      let control;
      if (field.enum) {
        control = node("select");
        for (const option of field.enum) {
          const item = node("option", pretty(option));
          item.value = option;
          control.append(item);
        }
        control.value = values[key];
      } else {
        control = node("input");
        if (field.type === "boolean") { control.type = "checkbox"; control.checked = values[key]; }
        else if (field.type === "string") { control.value = values[key]; control.pattern = field.pattern; control.placeholder = "Automatic"; }
        else { control.type = "number"; control.required = true; control.min = field.minimum; control.max = field.maximum; control.value = values[key]; }
      }
      control.name = key;
      row.append(detail, control);
      if (key === "symbol") {
        const search = node("button", "Find instrument");
        search.type = "button";
        search.dataset.instrumentTarget = "preference-symbol";
        row.append(search);
      }
      group.append(row);
    }
    return group;
  });
  $("settings-fields").replaceChildren(...groups);
  filterSettings();
  $("apply-settings").disabled = !settingsDirty();
}
function filterSettings() {
  const query = $("settings-search").value.trim().toLowerCase();
  all(".setting-row").forEach((row) => { row.hidden = !row.textContent.toLowerCase().includes(query); });
  all(".setting-group").forEach((group) => { group.hidden = [...group.querySelectorAll(".setting-row")].every((row) => row.hidden); });
}
async function refreshSettingsHistory() {
  const records = await api("preferences/history");
  $("settings-history").replaceChildren(...(records.length ? records.map((record) => {
    const row = node("div", undefined, "setting-row");
    row.append(node("span", stamp(record.created_at) + " · " + Object.keys(record.changes).map(pretty).join(", ")));
    if (record.before) row.append(button("Load prior values", () => {
      renderSettings(record.before);
      text("settings-message", "Prior values loaded. Save to apply.");
    }));
    return row;
  }) : [empty("No configuration revisions yet.")]));
}
function applyPreferences(values) {
  state.preferences = { ...values };
  document.documentElement.dataset.theme = values.theme;
  document.documentElement.dataset.density = values.density;
  $("chart-type").value = values.chart_type;
  setPressed($("volume"), values.volume);
  setPressed($("sma"), values.sma);
  all("[data-interval]").forEach((item) => setPressed(item, item.dataset.interval === values.interval));
}
function chartSetting(key, value) {
  if (!state.preferences) return;
  applyPreferences({ ...state.preferences, [key]: value });
  loadChart().catch((error) => toast(error.message));
}

const TAB_HASH = {
  "terminal:chart": "#chart", "terminal:scanner": "#scanner", "terminal:session": "#session",
  "ai-center:live": "#live", "ai-center:agents": "#agents", "ai-center:router": "#ai-router",
  "research-studio:market-research": "#market-research", "research-studio:buddy": "#buddy",
  "research-studio:investment": "#investment", "research-studio:intelligence": "#intelligence",
  "portfolio:blotter": "#portfolio", "portfolio:performance": "#performance",
  "portfolio:holdings": "#holdings", "portfolio:backtest": "#research",
  "settings:market-data": "#settings/market-data",
  "settings:ai-providers": "#settings/ai-providers",
  "settings:trading-risk": "#settings/trading-risk",
  "settings:notifications": "#settings/notifications",
  "settings:system-recovery": "#settings/system-recovery",
  "settings:upstox": "#upstox", "settings:ai": "#providers", "settings:risk": "#risk", "settings:system": "#settings",
};

function renderWorkspaceTabs(workspace, activeTab) {
  const bar = $("workspace-tabs");
  const panel = $("workspace-content");
  const cfg = window.NexusStore?.WORKSPACES[workspace];
  const restoreFocus = bar.contains(document.activeElement);
  if (!bar || !cfg || !cfg.tabs.length) {
    if (bar) bar.hidden = true;
    for (const attr of ["role", "aria-labelledby"]) panel.removeAttribute(attr);
    panel.tabIndex = -1;
    return;
  }
  bar.hidden = false;
  bar.replaceChildren(...cfg.tabs.map((item) => {
    const tabBtn = button(item.label, () => {
      const targetHash = TAB_HASH[`${workspace}:${item.id}`] || `#${workspace}/${item.id}`;
      location.hash = targetHash;
    });
    tabBtn.id = `tab-${workspace}-${item.id}`;
    tabBtn.setAttribute("role", "tab");
    tabBtn.setAttribute("aria-selected", String(item.id === activeTab));
    tabBtn.setAttribute("aria-controls", panel.id);
    tabBtn.tabIndex = item.id === activeTab ? 0 : -1;
    return tabBtn;
  }));
  const selected = bar.querySelector('[aria-selected="true"]');
  if (selected) {
    panel.setAttribute("role", "tabpanel");
    panel.setAttribute("aria-labelledby", selected.id);
    panel.tabIndex = 0;
    if (restoreFocus) selected.focus({ preventScroll: true });
  }
}

$("workspace-tabs").addEventListener("keydown", (event) => {
  if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
  const tabs = [...event.currentTarget.querySelectorAll('[role="tab"]')];
  const index = tabs.indexOf(event.target);
  if (index < 0) return;
  event.preventDefault();
  const next = event.key === "Home" ? 0 : event.key === "End" ? tabs.length - 1 :
    (index + (event.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length;
  for (const [position, tab] of tabs.entries()) tab.tabIndex = position === next ? 0 : -1;
  tabs[next].focus({ preventScroll: true });
});

function marketPresentation(phase, source) {
  if (source === "SIMULATED") return { market: "SIMULATED", quote: "SIMULATED" };
  const open = ["NORMAL_OPEN", "MARKET_OPEN"].includes(phase);
  const closed = ["NORMAL_CLOSE", "CLOSING_START", "CLOSING_END", "MARKET_CLOSED"].includes(phase);
  const market = open ? "MARKET OPEN" : closed ? "MARKET CLOSED" : phase?.startsWith("PRE_OPEN") ? "PRE-OPEN" : "MARKET STATUS UNAVAILABLE";
  const quote = source === "HISTORICAL" ? "HISTORICAL" : source === "STALE" || source === "LIVE" && closed ? "STALE" :
    source === "LIVE" && open ? "LIVE" : "UNAVAILABLE";
  return { market, quote };
}

async function refreshOverview() {
  if (state.page !== "overview") return;
  try {
    const [ws, disc] = await Promise.all([
      read("workstation/state").catch(() => null),
      read("discovery").catch(() => null),
    ]);
    if (state.page !== "overview") return;
    NexusStore.set("workstation", ws);
    NexusStore.set("marketCoverage", disc?.coverage ?? null);
    if (ws?.session) {
      const s = ws.session;
      const active = ["ACTIVE", "PAUSED", "WIND_DOWN"].includes(s.state);
      text("ov-session-badge", s.state.replaceAll("_", " "));
      const mode = s.mode === "paper" ? "Autonomous paper" : s.mode === "monitor" ? "Monitor only" : "Trading session";
      text("ov-session-state", active ? `${mode} · ${s.state.toLowerCase().replaceAll("_", " ")}` : "No active trading session");
      text("ov-session-capital", s.ends ? `Session ends ${stamp(s.ends * 1000)} IST` : "New entries require an authorized paper session");
      text("ov-session-cta", active ? "Manage session" : "Session setup");
    }
    const cov = disc?.coverage;
    if (cov) {
      text("ov-coverage-ratio", `${(cov.unique_listings_attempted ?? cov.scanned ?? 0).toLocaleString("en-IN")} / ${(cov.eligible ?? cov.universe ?? 0).toLocaleString("en-IN")}`);
      const { market } = marketPresentation(cov.market_phase === "MARKET_STATUS_UNKNOWN" ? state.data?.market_session :
        cov.market_phase ?? state.data?.market_session, ws?.market_data ?? state.data?.quote_source);
      const observed = cov.snapshot_at ?? ws?.scan?.observed ?? cov.last_full_at;
      text("ov-coverage-note", `${market} · ${observed ? `${cov.snapshot_at ? "Last scan" : ws?.scan?.observed ? "Last session scan" : "Recorded full coverage"} ${stamp(observed * 1000)} IST` : cov.snapshot_day ? `${cov.snapshot_day} snapshot` : "Scan timestamp unavailable"}`);
      text("ov-fresh", `${(cov.quotes_fresh_active ?? cov.fresh ?? 0).toLocaleString("en-IN")} Fresh`);
      text("ov-stale", `${(cov.stale ?? 0).toLocaleString("en-IN")} Stale`);
      text("ov-missing", `${(cov.unavailable ?? 0).toLocaleString("en-IN")} Missing`);
    }
    const agents = Object.entries(ws?.agents ?? {}).filter(([, info]) => info.symbol);
    const first = agents[0];
    text("ov-agent-summary", ws ? first ? `${agents.length} active · ${first[0]} on ${displayLabel(first[1].symbol)}` : "Analysts idle" : "Agent status unavailable");
    text("ov-admission", ws?.admission?.reason ?? (ws?.engine_error ? "Trading engine needs attention" : "No active shortlist decision"));
    text("ov-risk", ws ? ws.emergency_stop ? "Emergency stop active" : ws.protection?.waiting ? `${ws.protection.waiting} awaiting executable data` :
      ws.open_positions ? `${ws.protection?.managed ?? "—"} of ${ws.open_positions} positions managed` : "No open paper positions" : "Protection status unavailable");
    const opps = (ws?.opportunities ?? []).filter(item => item.decision_id).slice(0, 6);
    const signature = JSON.stringify(opps);
    if (signature !== state.overviewOpportunities) {
      state.overviewOpportunities = signature;
      $("ov-opportunities").replaceChildren(opps.length ? makeTable(["Instrument", "Outcome", "Rank", "Reason"],
        opps.map(o => [displayLabel(o.symbol), o.state.replaceAll("_", " "), o.rating ?? "—", o.reason || "—"])) : empty("No recorded decisions for the last session."));
    }
  } catch { /* keep overview resilient */ }
}

function navigate() {
  const resolved = window.NexusStore
    ? window.NexusStore.resolveRoute(location.hash)
    : { workspace: "overview", tab: null, view: (location.hash.slice(1) || "overview"), route: location.hash.slice(1) || "overview" };
  const { workspace, tab, view } = resolved;
  if (resolved.unknown) window.dispatchEvent(new CustomEvent("nexus:route-unknown", { detail: resolved.unknown }));
  if (state.page === "settings" && view !== "settings" && settingsDirty() && !discardConfirmed) {
    const target = location.hash;
    history.replaceState(null, "", "#settings");
    confirmAction("Discard unsaved settings?", "Your unsaved settings changes will be lost.")
      .then((ok) => { if (ok) { discardConfirmed = true; location.hash = target; } });
    return;
  }
  discardConfirmed = false;
  if (state.page === "settings" && view !== "settings" && state.saved) renderSettings(state.saved);
  NexusStore.rememberScroll($("workspace"));
  state.page = view;
  document.documentElement.dataset.nexusView = view;
  document.documentElement.dataset.nexusWorkspace = workspace;
  for (const link of nav) {
    const match = (link.dataset.navFor?.split(" ") ?? []).includes(workspace) || link.hash === "#" + workspace;
    if (match) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  const wsCfg = window.NexusStore?.WORKSPACES[workspace];
  text("page-title", view === "monitor" ? "Session monitor" : view === "missing" ? "Workspace unavailable" : (wsCfg?.label || "Overview"));
  text("section-label", "");
  renderWorkspaceTabs(workspace, tab);
  document.documentElement.classList.toggle("compact-window", view === "monitor");
  document.title = view === "monitor" ? "NEXUS PRO | Session Monitor" : "NEXUS PRO | Trading Workstation";
  const visible = window.NexusStore ? window.NexusStore.activeViews(workspace, tab, view) : new Set([view]);
  all("[data-views]").forEach((element) => {
    element.hidden = !element.dataset.views.split(" ").some((token) => visible.has(token));
  });
  for (const id of ["market-grid", "lower-grid"]) $(id).hidden = [...$(id).children].every((child) => child.hidden);
  if (window.NexusStore) window.NexusStore.setPage(view, $("workspace"), { workspace, tab });
  if (visible.has("system")) refreshSystem().catch((error) => toast(error.message));
  if (visible.has("agents")) refreshDecisions().catch((error) => toast(error.message));
  if (visible.has("settings")) refreshSettingsHistory().catch((error) => toast(error.message));
  if (visible.has("upstox")) refreshUpstox(true).catch((error) => text("upstox-message", error.message));
  if (visible.has("providers")) refreshProviders(true).catch((error) => text("provider-message", error.message));
  if (visible.has("engine")) refreshEngine(true).catch((error) => text("engine-message", error.message));
  if (visible.has("research")) walkHistory().catch((error) => text("walk-message", error.message));
  window.dispatchEvent(new CustomEvent("nexus:view", { detail: { page: view, workspace, tab, symbol: state.symbol, fixture: state.data?.quote_source === "SIMULATED" } }));
  if (visible.has("chart")) loadChart().catch((error) => toast(error.message));
  else chartController?.abort();
}
function confirmAction(title, description, labels = {}) {
  const dialog = $("confirm");
  const cancel = dialog.querySelector('[value="cancel"]');
  const ok = dialog.querySelector('[value="confirm"]');
  text("confirm-title", title);
  text("confirm-message", description);
  cancel.textContent = labels.cancel ?? "Cancel";
  ok.textContent = labels.confirm ?? "Confirm";
  dialog.returnValue = "cancel";
  dialog.showModal();
  cancel.focus();
  return new Promise((resolve) => dialog.addEventListener("close", () => resolve(dialog.returnValue === "confirm"), { once: true }));
}
window.nexusConfirm = confirmAction;
let discardConfirmed = false;

function connection(online, label) {
  state.connected = online;
  const display = $("connection");
  display.replaceChildren(node("i"), document.createTextNode(label));
  display.className = online ? "up" : "down";
  if (state.data) renderAccount(state.data);
}

function connectStream() {
  const protocol = location.protocol === "https:" ? "wss:" : "ws:";
  const socket = new WebSocket(protocol + "//" + location.host + "/api/stream?delta=1");
  socket.addEventListener("message", (event) => {
    const data = JSON.parse(event.data);
    if (data.kind === "market_ribbon") {
      if (state.data) state.data.market_session = data.market_session;
      renderMarketRibbon(data);
      return;
    }
    state.connected = true;
    window.NexusStore?.set("connected", true);
    window.NexusStore?.set("portfolio", data);
    $("connection").className = "up";
    $("connection").replaceChildren(node("i"), document.createTextNode("Backend stream connected"));
    const sourceChanged = state.data?.quote_source !== data.quote_source;
    renderAccount(data);
    if (data.quote_source !== "SIMULATED") {
      if (["chart", "scanner"].includes(state.page) && (sourceChanged || Date.now() - (state.lastScannerCheck || 0) > 5000)) {
        state.lastScannerCheck = Date.now();
        api("scanner").then(setRows).catch(() => {});
      }
      if (state.page === "chart" && (sourceChanged || Date.now() - (state.lastChartCheck || 0) > 30000)) {
        state.lastChartCheck = Date.now();
        loadChart().catch(() => {});
      }
    }
    if (state.page === "upstox") refreshUpstox(false).catch(() => {});
    if (state.page === "engine") refreshEngine(false).catch(() => {});
    if (state.page === "agents") refreshDecisions().catch(() => {});
    if (state.page === "system") refreshSystem().catch(() => {});
  });
  socket.addEventListener("close", () => {
    connection(false, "Backend stream disconnected");
    setTimeout(connectStream, 3000);
  });
}

for (const header of all("[data-sort]")) header.addEventListener("click", () => {
  const key = header.dataset.sort;
  state.direction = key === state.sort ? -state.direction : key === "symbol" ? 1 : -1;
  state.sort = key;
  renderWatch();
});
for (const control of all("[data-interval]")) control.addEventListener("click", () => chartSetting("interval", control.dataset.interval));
$("watch-search").addEventListener("input", () => { state.watchPage = 0; renderWatch(); });
$("watch-prev").addEventListener("click", () => { state.watchPage--; renderWatch(); });
$("watch-next").addEventListener("click", () => { state.watchPage++; renderWatch(); });
$("watch-export").addEventListener("click", () => {
  const rows = visibleRows().map((row) => [row.symbol, row.name, row.price ?? "", row.change_pct ?? "", row.volume_ratio ?? "", row.momentum_score ?? "", row.source ?? "SIMULATED"]);
  const csv = [["Symbol", "Company", "LTP INR", "Change %", "Relative volume", "Momentum score", "Source"], ...rows]
    .map((row) => row.map((item) => '"' + String(item).replaceAll('"', '""') + '"').join(",")).join("\r\n");
  const url = URL.createObjectURL(new Blob([csv], { type: "text/csv;charset=utf-8" }));
  const link = node("a");
  link.href = url;
  link.download = "nexus-simulator-watchlist.csv";
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
});
$("symbol-picker-btn")?.addEventListener("click", () => {
  const menu = $("symbol-picker-menu");
  const open = menu.hidden;
  menu.hidden = !open;
  $("symbol-picker-btn").setAttribute("aria-expanded", String(open));
  if (open) { $("symbol-picker-input").value = ""; renderSymbolPicker(); $("symbol-picker-input").focus(); }
});
$("symbol-picker-input")?.addEventListener("input", renderSymbolPicker);
document.addEventListener("click", (event) => {
  const picker = $("symbol-picker");
  if (picker && !picker.contains(event.target)) {
    $("symbol-picker-menu").hidden = true;
    $("symbol-picker-btn")?.setAttribute("aria-expanded", "false");
  }
});
$("chart-type").addEventListener("change", (event) => chartSetting("chart_type", event.target.value));
$("chart-period").addEventListener("change", (event) => {
  endReplay();
  state.chartCustom = null;
  $("chart-dates").hidden = event.target.value !== "custom";
  if (!$("chart-dates").hidden && $("chart-tools-drawer")) $("chart-tools-drawer").open = true;
  if ($("chart-dates").hidden) loadChart().catch((error) => toast(error.message));
});
$("chart-dates").addEventListener("submit", (event) => {
  event.preventDefault();
  state.chartCustom = { start: $("chart-from").value, end: $("chart-to").value, interval: $("chart-resolution").value };
  loadChart().catch((error) => toast(error.message));
});
$("chart-study").addEventListener("change", () => loadChart().catch((error) => toast(error.message)));
$("volume").addEventListener("click", () => chartSetting("volume", !state.preferences?.volume));
$("sma").addEventListener("click", () => chartSetting("sma", !state.preferences?.sma));
$("reset-chart").addEventListener("click", () => state.chart?.timeScale().fitContent());
$("max-chart").addEventListener("click", () => {
  const task = document.fullscreenElement ? document.exitFullscreen() : $("chart-panel").requestFullscreen();
  task.catch((error) => toast(error.message));
});
const compactRail = matchMedia("(max-width: 850px)");
const shell = document.querySelector(".app-shell");
function updateRail(restoreFocus = false) {
  const overlay = compactRail.matches && shell.classList.contains("nav-overlay-open");
  $("rail-scrim").hidden = !overlay;
  $("workspace").inert = overlay;
  $("rail-toggle").setAttribute("aria-expanded", String(compactRail.matches ? overlay : !shell.classList.contains("collapsed")));
  if (overlay) ($("rail").querySelector('[aria-current="page"]') ?? nav[0]).focus({ preventScroll: true });
  else if (restoreFocus) $("rail-toggle").focus({ preventScroll: true });
}
function closeRail(restoreFocus = false) {
  if (shell.classList.contains("nav-overlay-open")) {
    shell.classList.remove("nav-overlay-open");
    updateRail(restoreFocus);
  }
}
$("rail-toggle").addEventListener("click", () => {
  shell.classList.toggle(compactRail.matches ? "nav-overlay-open" : "collapsed");
  updateRail();
});
$("rail-scrim").addEventListener("click", () => closeRail(true));
$("rail").addEventListener("click", event => {
  if (compactRail.matches && event.target.closest("a")) closeRail(true);
});
document.addEventListener("keydown", event => { if (event.key === "Escape") closeRail(true); });
compactRail.addEventListener("change", () => { closeRail(); updateRail(); });
updateRail();
document.querySelector(".skip-workspace").addEventListener("click", event => {
  event.preventDefault();
  $("workspace-content").focus();
});
$("positions-tab").addEventListener("click", () => { state.tab = "positions"; renderRecords(); });
$("orders-tab").addEventListener("click", () => { state.tab = "orders"; renderRecords(); });
$("decision-search").addEventListener("input", renderDecisions);
$("activity-search").addEventListener("input", renderEvents);
$("refresh-system").addEventListener("click", () => refreshSystem().catch((error) => toast(error.message)));
window.addEventListener("hashchange", navigate);
window.addEventListener("nexus:recorded-quote", (event) => { state.recordedQuote = event.detail; updateSymbolQuote(state.symbol); });
window.addEventListener("nexus:instrument-picked", ({ detail: { target, row } }) => {
  if (target === "terminal") selectSymbol(row.symbol);
  if (target === "backtest-symbol") {
    const select = $(target);
    if (![...select.options].some((item) => item.value === row.symbol)) select.append(node("option", row.symbol));
    select.value = row.symbol;
    select.dispatchEvent(new Event("change", { bubbles: true }));
  }
  if (target === "preference-symbol") {
    const field = $("settings-fields").querySelector("[name=symbol]");
    field.value = row.symbol;
    field.dispatchEvent(new Event("input", { bubbles: true }));
  }
  if (target === "research-symbols") {
    const field = $(target);
    field.value = [...new Set([...field.value.split(",").map((item) => item.trim()).filter(Boolean), row.symbol])].join(", ");
  }
});
window.addEventListener("beforeunload", (event) => {
  if (!settingsDirty()) return;
  event.preventDefault();
  event.returnValue = "";
});
$("settings-search").addEventListener("input", filterSettings);
$("settings-form").addEventListener("input", () => { $("apply-settings").disabled = !settingsDirty(); });
$("restore-defaults").addEventListener("click", () => {
  if (!state.schema) return;
  renderSettings(Object.fromEntries(Object.entries(state.schema).map(([key, field]) => [key, field.default])));
  text("settings-message", "Defaults loaded. Save to apply.");
});
$("settings-export").addEventListener("click", () => {
  if (!state.saved) return;
  const blob = new Blob([JSON.stringify({ version: 1, values: state.saved }, null, 2)], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const link = node("a");
  link.href = url;
  link.download = "nexus-settings.json";
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
});
$("settings-import-button").addEventListener("click", () => $("settings-import").click());
$("settings-import").addEventListener("change", async (event) => {
  const file = event.target.files[0];
  if (!file) return;
  try {
    if (!state.schema || file.size > 16_384) throw new Error("Settings file is unavailable or too large.");
    const { version, values } = JSON.parse(await file.text());
    if (version !== 1 || !values || Object.keys(values).length !== Object.keys(state.schema).length) {
      throw new Error("Expected a complete Nexus settings export with schema version 1.");
    }
    for (const [key, field] of Object.entries(state.schema)) {
      const value = values[key];
      const valid = field.enum ? field.enum.includes(value) : field.type === "boolean" ? typeof value === "boolean"
        : field.type === "string" ? typeof value === "string" && new RegExp(field.pattern).test(value)
        : Number.isInteger(value) && value >= field.minimum && value <= field.maximum;
      if (!valid) throw new Error("Invalid value for " + pretty(key) + ".");
    }
    renderSettings(values);
    text("settings-message", "Imported values loaded. Save to apply.");
  } catch (error) { text("settings-message", error.message); }
  finally { event.target.value = ""; }
});
$("settings-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  $("apply-settings").disabled = true;
  try {
    state.saved = await api("preferences", "PUT", readSettings());
    applyPreferences(state.saved);
    selectSymbol(state.saved.symbol, { prioritize: false });
    renderSettings(state.saved);
    text("settings-message", "Saved and applied.");
    await Promise.all([refreshSystem(), refreshSettingsHistory()]);
  } catch (error) {
    text("settings-message", error.message);
  } finally { $("apply-settings").disabled = !settingsDirty(); }
});
$("ticket")?.addEventListener("input", () => {
  if ($("paper-plan-result")) $("paper-plan-result").hidden = true;
  renderTicket();
});
$("ticket")?.addEventListener("submit", async (event) => {
  event.preventDefault();
  if ($("submit-order").disabled) return;
  const order = { symbol: state.symbol, side: $("side").value, quantity: $("quantity").valueAsNumber, request_id: crypto.randomUUID() };
  state.orderReview = true;
  $("submit-order").disabled = true;
  try {
    const estimate = await api("orders/estimate", "POST", order);
    const permissions = state.data?.manual_orders;
    if (permissions && order.side === "BUY") {
      if (!Number.isFinite($("ticket-stop").valueAsNumber) || !Number.isFinite($("ticket-target").valueAsNumber)) {
        throw new Error("Enter a stop and target to review this paper buy.");
      }
      const report = await api("paper/validate-trade-plan", "POST", {
        symbol: order.symbol, exchange: order.symbol.startsWith("BSE:") ? "BSE" : "NSE",
        side: order.side, quantity: order.quantity, session_id: permissions.session_id,
        entry_price: Math.round(estimate.price * 100),
        stop_price: Math.round($("ticket-stop").valueAsNumber * 100),
        target_price: Math.round($("ticket-target").valueAsNumber * 100),
        trade_reason: $("ticket-reason").value,
      });
      const result = $("paper-plan-result");
      const items = node("ul");
      for (const check of report.checks) {
        const status = check.passed ? "Pass" : check.blocking ? "Blocked" : "Review";
        items.append(node("li", `${status} · ${check.name} · ${check.detail}${check.fix_suggestion ? " · " + check.fix_suggestion : ""}`));
      }
      result.replaceChildren(node("strong", report.trade_allowed ? "Checklist passed" : "Checklist blocked"), items,
        ...report.blocking_reasons.map((reason) => node("p", reason)));
      result.hidden = false;
      if (!report.plan_id) {
        ticketNote("Paper buy blocked. Review the checklist.", "blocked");
        return;
      }
      order.plan_id = report.plan_id;
    }
    if (!await confirmAction("Confirm paper order", `${order.side} ${order.quantity} ${order.symbol} at ${money(estimate.price)}. ` +
      `Estimated charges ${money(estimate.fees_paise / 100)}. Estimated settlement ${money(estimate.net_paise / 100)}.`)) return;
    order.price = estimate.price;
    let fill;
    try { fill = await api("orders", "POST", order); } catch (error) {
      const stop = error.status === 409 && error.detail?.code === "EMERGENCY_STOP_CONFIRM_REQUIRED" ? error.detail : null;
      if (!stop) throw error;
      const message = `${stop.message} ${order.side} ${stop.quantity} ${stop.symbol}; you hold ${stop.held}.`;
      const sell = await confirmAction("Emergency Stop: sell or hold?", message, { cancel: "Hold", confirm: "Sell" });
      if (!sell) { ticketNote("Position held. No order sent.", "blocked"); return; }
      fill = await api("orders", "POST", { ...order, emergency_exit_confirmed: true });
    }
    try { renderAccount(await api("dashboard")); } catch { /* The stream will refresh the balance after reconnect. */ }
    ticketNote("Paper fill #" + fill.id + " · " + money(fill.price), "filled");
  } catch (error) { ticketNote(error.message, "blocked"); }
  finally {
    state.orderReview = false;
    renderTicket();
    // The button was disabled while the dialog closed, so the browser could not restore focus to it.
    if (document.activeElement === document.body && !$("submit-order").disabled) $("submit-order").focus();
  }
});
$("emergency").addEventListener("click", async () => {
  const active = !state.data.emergency_stop;
  if (!await confirmAction(active ? "Pause paper orders" : "Resume paper orders", active
    ? "Pause all paper orders except protective exits." : "Resume paper orders, including autonomous entries.")) return;
  state.stopPending = true;
  $("emergency").disabled = true;
  try {
    await api("emergency-stop", "POST", { active });
    renderAccount(await api("dashboard"));
    toast(active ? "Paper orders paused." : "Paper orders resumed.");
  } catch (error) { toast(error.message); }
  finally { state.stopPending = false; $("emergency").disabled = !state.connected; }
});
$("analyse").addEventListener("click", async () => {
  const action = $("analyse");
  action.disabled = true;
  try {
    const decision = await api("decisions/" + encodeURIComponent(state.symbol), "POST");
    if (decision.research_id) {
      const dest = new URL(location.href);
      dest.searchParams.set("research", decision.research_id);
      dest.hash = "market-research";
      location.assign(dest);
      return;
    }
    showDecision(decision);
    await refreshDecisions();
  } catch (error) { toast(error.message); }
  finally { action.disabled = false; }
});

function resetSecret(id) {
  $(id).value = "";
  $(id).type = "password";
}

async function refreshUpstox(fill) {
  const status = await api("upstox/status");
  if (fill || !state.upstoxReady) {
    $("upstox-auth").value = status.auth_type;
    $("upstox-created").value = status.created ?? "";
    $("upstox-expires").value = status.expires ?? "";
    $("upstox-exchange").value = status.exchange;
    $("upstox-universe").value = status.universe_limit;
    $("upstox-depth-cap").value = status.full_depth_limit ?? 0;
    $("upstox-scan-batch").value = status.scan_batch_size;
    $("upstox-scan-pace").value = status.scan_interval_seconds;
    $("upstox-rotate").checked = status.rotate_subscriptions;
    $("upstox-static").checked = status.static_ip_registered;
    state.upstoxReady = true;
  }
  $("upstox-token").placeholder = status.credential_saved ? "Credential saved · enter only to replace" : "Paste token";
  const stampIst = (v) => v ? `${stamp(v)} IST` : "—";
  const catalogBreakdown = status.catalog_by_exchange && typeof status.catalog_by_exchange === "object"
    ? Object.entries(status.catalog_by_exchange).sort(([a], [b]) => a.localeCompare(b)).map(([ex, n]) => `${ex} ${n}`).join(" · ")
    : "";
  const tokenStatusLabel = (status.token_status ?? "UNKNOWN").replaceAll("_", " ");
  definitions("upstox-status", [
    ["Credential", status.credential_saved ? "Stored with Windows DPAPI" : "Missing"],
    ["Remaining validity", status.remaining_seconds == null ? (status.remaining_days == null ? "Unknown · Set expiry" : status.remaining_days + " days") : `${Math.ceil(status.remaining_seconds / 60)} min`],
    ["Market feed", status.market_data],
    ["WebSocket", status.websocket],
    ["Full depth / LTPC subscriptions", `${status.full_depth_subscriptions ?? 0} / ${status.subscriptions - (status.full_depth_subscriptions ?? 0)}`],
    ["WebSocket reconnects / unreadable frames", `${status.reconnect_count ?? 0} / ${status.invalid_frames ?? 0}`],
    ["Catalog entries loaded", catalogBreakdown ? `${status.catalog_size} (${catalogBreakdown})` : status.catalog_size],
    ["Rate-limit responses", status.rate_limit_count],
    ["Rate-limit cooldown", status.retry_after_seconds ? status.retry_after_seconds + " s" : "None"],
    ["Ticks received", status.tick_count],
    ["Last tick", status.last_tick ? stampIst(status.last_tick * 1000) : "—"],
    ["Feed age", status.feed_age_seconds == null ? "—" : status.feed_age_seconds + " s"],
    ["Market frame age", status.frame_age_seconds == null ? "—" : status.frame_age_seconds + " s"],
    ["Duplicate / out-of-order ticks discarded", `${status.duplicates ?? 0} / ${status.out_of_order ?? 0}`],
    ["Last API latency", status.api_latency_ms == null ? "—" : status.api_latency_ms + " ms"],
    ["API latency p50 / p95", status.api_p50_ms == null ? "—" : `${status.api_p50_ms} / ${status.api_p95_ms} ms`],
    ["Last successful connection test", stampIst(status.last_test)],
    ["Last REST quote", status.last_rest_quote_at ? stampIst(status.last_rest_quote_at * 1000) : "—"],
    ["Token status", (status.auth_type === "oauth" && (status.token_status === "EXPIRING_SOON" || status.token_status === "EXPIRED"))
      ? `${tokenStatusLabel} — Standard OAuth expires daily at 03:30 IST (Upstox rule). Reconnect now or switch to Analytics read-only token (valid up to 1 year, no 03:30 IST expiry).`
      : status.token_status === "EXPIRING_SOON"
        ? `${tokenStatusLabel} (Upstox OAuth resets daily at 03:30 IST)`
        : tokenStatusLabel],
    ["Token issuance", status.created || (status.issued_at ? stampIst(status.issued_at * 1000) : "Unknown")],
    ["Token expiry", status.expires || (status.expires_at ? stampIst(status.expires_at * 1000) : "Unknown · Set expiry")],
    ["Market permissions", "Read-only GET + V3 feed"],
    ["Account permissions", status.static_ip_registered ? "Local IP gate enabled · Upstox enforces whitelist" : "Disabled"],
  ]);
  $("upstox-errors").replaceChildren(status.errors.length ? makeTable(["Time IST", "Operation", "Error"],
    status.errors.map((item) => [stamp(item.time), item.operation, item.message])) : empty("No API errors recorded."));
}

$("upstox-show").addEventListener("click", () => {
  const field = $("upstox-token");
  field.type = field.type === "password" ? "text" : "password";
  setPressed($("upstox-show"), field.type === "text");
  text("upstox-show", field.type === "text" ? "Hide token" : "Show token");
});

$("upstox-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const payload = {
    auth_type: $("upstox-auth").value, token: $("upstox-token").value,
    created: $("upstox-created").value || null, expires: $("upstox-expires").value || null,
    exchange: $("upstox-exchange").value, universe_limit: $("upstox-universe").valueAsNumber,
    full_depth_limit: $("upstox-depth-cap").valueAsNumber,
    scan_batch_size: $("upstox-scan-batch").valueAsNumber,
    scan_interval_seconds: $("upstox-scan-pace").valueAsNumber, rotate_subscriptions: $("upstox-rotate").checked,
    static_ip_registered: $("upstox-static").checked,
  };
  resetSecret("upstox-token");
  text("upstox-show", "Show token");
  setPressed($("upstox-show"), false);
  $("upstox-save").disabled = true;
  try {
    await api("upstox/settings", "PUT", payload);
    text("upstox-message", "Saved. Connecting to Upstox.");
    await refreshUpstox(true);
  } catch (error) { text("upstox-message", error.message); }
  finally { $("upstox-save").disabled = false; }
});

for (const action of ["test", "reconnect", "disconnect"]) {
  $("upstox-" + action).addEventListener("click", async () => {
    const control = $("upstox-" + action);
    control.disabled = true;
    try {
      await api(action === "test" ? "upstox/test" : "upstox/connection/" + action, "POST");
      text("upstox-message", { test: "Authenticated quote request passed.", reconnect: "Reconnecting.", disconnect: "Upstox disconnected." }[action]);
    } catch (error) { text("upstox-message", error.message); }
    finally {
      control.disabled = false;
      refreshUpstox(false).catch(() => {});
    }
  });
}

$("upstox-query").addEventListener("submit", async (event) => {
  event.preventDefault();
  $("upstox-query-run").disabled = true;
  text("upstox-result", "Requesting Upstox data…");
  const dataset = $("upstox-dataset").value;
  const day = $("upstox-query-date").value;
  const query = new URLSearchParams({ exchange: $("upstox-query-exchange").value });
  if (dataset === "instruments") query.set("q", $("upstox-search").value);
  else {
    query.set("key", $("upstox-key").value.trim());
    if (day) { query.set("expiry", day); query.set("day", day); }
    if (dataset === "brokerage") {
      query.set("price", $("upstox-price").value);
      query.set("quantity", $("upstox-qty").value);
      query.set("side", $("upstox-quote-side").value);
      query.set("product", $("upstox-fee-product").value);
    }
  }
  try {
    const result = await api("upstox/" + (dataset === "instruments" ? "instruments" : "data/" + dataset) + "?" + query);
    text("upstox-result", JSON.stringify(result, null, 2).slice(0, 120000));
  } catch (error) { text("upstox-result", error.message); }
  finally { $("upstox-query-run").disabled = false; }
});

const providerNames = { openai: "OpenAI", gemini: "Google Gemini", anthropic: "Anthropic Claude", groq: "Groq",
  openrouter: "OpenRouter", ollama: "Ollama", compatible: "OpenAI-compatible" };
function providerOptions() {
  return Object.entries(providerNames).map(([value, label]) => {
    const option = node("option", label); option.value = value; return option;
  });
}
$("provider-name").replaceChildren(...providerOptions());
$("engine-provider").replaceChildren(...providerOptions());

async function refreshProviders(fill) {
  const entries = await api("providers");
  const provider = entries[$("provider-name").value];
  if (!provider) return;
  const config = provider.settings;
  if (fill) {
    $("provider-enabled").checked = config.enabled;
    $("provider-free").checked = config.free_tier_confirmed;
    $("provider-model").value = config.model;
    $("provider-endpoint").value = config.endpoint;
    $("provider-endpoint").placeholder = provider.default_endpoint || "Enter an endpoint";
    $("provider-timeout").value = config.timeout;
    $("provider-daily").value = config.daily_tokens;
    $("provider-request-cap").value = config.daily_requests;
    $("provider-monthly").value = config.monthly_tokens;
    $("provider-input-rate").value = config.input_usd_per_million;
    $("provider-output-rate").value = config.output_usd_per_million;
    $("provider-concurrency").value = config.concurrency;
    $("provider-local-slots").hidden = $("provider-name").value !== "ollama";
    if ($("provider-extra-endpoint-wrap")) $("provider-extra-endpoint-wrap").hidden = $("provider-name").value !== "compatible";
    resetSecret("provider-key");
  }
  const extraKeys = Array.isArray(provider.extra_keys) ? provider.extra_keys : [];
  const keyTotal = provider.key_count ?? (provider.credential_saved ? 1 : 0);
  const keySummary = keyTotal > 1
    ? `${keyTotal} (${provider.credential_saved ? "Primary + " : ""}${extraKeys.length} pool)`
    : (keyTotal === 1 ? "1 saved" : "None");
  $("provider-key").placeholder = provider.credential_saved ? "Credential saved · enter only to replace" : "Provider key";
  definitions("provider-status", [["API keys saved", keySummary], ["Health", provider.health.status], ["Last successful request", stamp(provider.health.last_success)],
    ["Latency", provider.health.latency_ms == null ? "—" : provider.health.latency_ms + " ms"],
    ["Last error", provider.health.last_error || "—"], ["Daily tokens", provider.usage.daily_tokens],
    ["Monthly tokens", provider.usage.monthly_tokens], ["Estimated monthly USD", provider.usage.estimated_monthly_usd]]);
  const extraBox = $("provider-extra-keys");
  const provName = $("provider-name").value;
  if ($("provider-models") && !$("provider-models").children.length && Array.isArray(state.router?.settings?.profiles)) {
    const known = [...new Set(state.router.settings.profiles.filter((p) => p.provider === provName).map((p) => p.model))];
    if (known.length) {
      $("provider-models").replaceChildren(...known.map((m) => { const o = node("option"); o.value = m; return o; }));
    }
  }
  if (extraBox) {
    if (!extraKeys.length) {
      extraBox.replaceChildren(empty("No additional pool keys saved for " + providerNames[provName] + "."));
    } else {
      const list = extraKeys.map((entry) => {
        const isPaid = entry.tier === "paid";
        const tierLabel = isPaid
          ? `PAID · ${entry.role_scope === "main_agent" ? "Main Agent" : "Any"} · ₹${Math.round(entry.monthly_cap_inr || 950)}/mo`
          : "FREE · Pool";
        const actions = node("span");
        actions.style.display = "inline-flex";
        actions.style.gap = "6px";
        const modelBtn = node("button", "Set model");
        modelBtn.type = "button";
        modelBtn.addEventListener("click", async () => {
          const entered = window.prompt(
            `Model ID for ${entry.label} (leave blank for any ${providerNames[provName]} model):`,
            entry.model || "",
          );
          if (entered === null) return;
          try {
            const cleanModel = entered.trim();
            await api(`providers/${provName}/keys/${entry.slot}`, "PATCH", { model: cleanModel });
            text("provider-extra-message", `Updated ${entry.label} model to ${cleanModel || "Any model"}.`);
            await refreshProviders(false);
          } catch (error) { text("provider-extra-message", error.message); }
        });
        const toggle = node("button", isPaid ? "Switch to Free" : "Switch to Paid (₹950/mo)");
        toggle.type = "button";
        toggle.addEventListener("click", async () => {
          try {
            const body = isPaid
              ? { tier: "free", role_scope: "any", monthly_cap_inr: 0 }
              : { tier: "paid", role_scope: "main_agent", monthly_cap_inr: 950 };
            await api(`providers/${provName}/keys/${entry.slot}`, "PATCH", body);
            text("provider-extra-message", `Updated ${entry.label} to ${isPaid ? "FREE · Pool" : "PAID · Main Agent (₹950/mo)"}.`);
            await refreshProviders(false);
          } catch (error) { text("provider-extra-message", error.message); }
        });
        const rm = node("button", "Remove");
        rm.type = "button";
        rm.addEventListener("click", async () => {
          if (!await confirmAction("Remove pool key", `Remove ${entry.label} from ${providerNames[provName]}?`)) return;
          try {
            await api(`providers/${provName}/keys/${entry.slot}`, "DELETE");
            text("provider-extra-message", `Removed ${entry.label}.`);
            await refreshProviders(false);
          } catch (error) { text("provider-extra-message", error.message); }
        });
        actions.append(modelBtn, toggle, rm);
        return [entry.label, `Slot #${entry.slot}`, entry.model || "Any model", tierLabel, entry.endpoint || "Default endpoint", actions];
      });
      extraBox.replaceChildren(makeTable(["Label", "Slot", "Model", "Tier / Role", "Endpoint", "Action"], list));
    }
  }
}
$("provider-name").addEventListener("change", () => {
  $("provider-models").replaceChildren();
  refreshProviders(true).catch((error) => text("provider-message", error.message));
});
$("provider-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const name = $("provider-name").value;
  const payload = { model: $("provider-model").value.trim(), token: $("provider-key").value,
    endpoint: $("provider-endpoint").value.trim(), enabled: $("provider-enabled").checked,
    free_tier_confirmed: $("provider-free").checked,
    timeout: $("provider-timeout").valueAsNumber, daily_tokens: $("provider-daily").valueAsNumber,
    daily_requests: $("provider-request-cap").valueAsNumber,
    monthly_tokens: $("provider-monthly").valueAsNumber, input_usd_per_million: $("provider-input-rate").valueAsNumber,
    output_usd_per_million: $("provider-output-rate").valueAsNumber, concurrency: $("provider-concurrency").valueAsNumber };
  try {
    await api("providers/" + name, "PUT", payload);
    resetSecret("provider-key");
    text("provider-message", "Provider saved.");
    await refreshProviders(true);
  } catch (error) { text("provider-message", error.message); }
});
$("provider-test").addEventListener("click", async () => {
  try {
    const result = await api("providers/" + $("provider-name").value + "/test", "POST");
    $("provider-models").replaceChildren(...result.models.map((name) => {
      const option = node("option"); option.value = name; return option;
    }));
    text("provider-message", "Connected · " + result.models.length + " models discovered.");
  } catch (error) { text("provider-message", error.message); }
  finally { refreshProviders(false).catch(() => {}); }
});
$("provider-remove").addEventListener("click", async () => {
  const name = $("provider-name").value;
  if (!await confirmAction("Remove API key", "Remove the saved " + providerNames[name] + " credential from this Windows profile?")) return;
  try {
    await api("providers/" + name + "/credential", "DELETE");
    text("provider-message", "Credential removed.");
    await refreshProviders(true);
  } catch (error) { text("provider-message", error.message); }
});
$("provider-extra-tier")?.addEventListener("change", () => {
  if ($("provider-extra-cap-wrap")) $("provider-extra-cap-wrap").hidden = $("provider-extra-tier").value !== "paid";
});
$("provider-extra-key-form")?.addEventListener("submit", async (event) => {
  event.preventDefault();
  const name = $("provider-name").value;
  const tier = $("provider-extra-tier")?.value || "free";
  const capRaw = $("provider-extra-cap")?.valueAsNumber;
  const payload = {
    label: $("provider-extra-label").value.trim(),
    token: $("provider-extra-token").value,
    endpoint: name === "compatible" ? $("provider-extra-endpoint").value.trim() : "",
    model: $("provider-extra-model")?.value.trim() || "",
    tier,
    role_scope: tier === "paid" ? "main_agent" : "any",
    monthly_cap_inr: tier === "paid" ? (Number.isFinite(capRaw) && capRaw > 0 ? capRaw : 950) : 0,
  };
  try {
    const res = await api(`providers/${name}/keys`, "POST", payload);
    resetSecret("provider-extra-token");
    $("provider-extra-label").value = "";
    if ($("provider-extra-endpoint")) $("provider-extra-endpoint").value = "";
    if ($("provider-extra-model")) $("provider-extra-model").value = "";
    if ($("provider-extra-tier")) $("provider-extra-tier").value = "free";
    if ($("provider-extra-cap-wrap")) $("provider-extra-cap-wrap").hidden = true;
    const mNote = res.model ? ` · model: ${res.model}` : "";
    text("provider-extra-message", `Added ${res.label}${mNote} (${res.key_count} total keys for ${providerNames[name]}).`);
    await refreshProviders(false);
  } catch (error) { text("provider-extra-message", error.message); }
});

async function refreshEngine(fill) {
  const [view, activity] = await Promise.all([api("engine"), api("activity")]);
  state.engine = view.settings;
  text("engine-state", view.state);
  if (fill || !state.engineReady) {
    const config = view.settings;
    $("engine-provider").value = config.provider;
    $("engine-interval").value = config.scan_seconds;
    $("engine-minimum").value = config.minimum_score;
    $("engine-shortlist").value = config.shortlist;
    $("engine-cooldown").value = config.cooldown;
    $("engine-timeout").value = config.timeout;
    $("engine-paper-slippage").value = config.paper_slippage_bps ?? 5;
    $("engine-paper-impact").value = config.paper_impact_bps ?? 5;
    $("engine-max-reviews").value = config.max_reviews_per_day;
    $("engine-clarifications").value = config.clarification_rounds;
    $("engine-cloud-market").checked = config.allow_cloud_market_evidence;
    $("engine-cloud-research").checked = config.allow_cloud_research_review === true;
    $("engine-cloud-research").disabled = !Object.hasOwn(config, "allow_cloud_research_review") || !$("engine-cloud-market").checked;
    $("engine-research-backup").checked = config.research_cloud_backup === true;
    $("engine-research-backup").disabled = !Object.hasOwn(config, "research_cloud_backup");
    $("engine-agents").replaceChildren(...view.roles.map((role) => {
      const label = node("label", role);
      const selector = node("select");
      selector.dataset.role = role;
      const fallback = node("option", "Use default"); fallback.value = "";
      selector.append(fallback, ...providerOptions());
      selector.value = config.agent_providers[role] ?? "";
      const model = node("input");
      model.dataset.roleModel = role;
      model.maxLength = 160;
      model.placeholder = "Provider default model";
      model.setAttribute("aria-label", role + " model override");
      model.value = config.agent_models[role] ?? "";
      label.append(selector, model);
      return label;
    }));
    state.engineReady = true;
  }
  definitions("engine-status", [["Session engine", view.state],
    ["Market feed", view.market], ["Protection worker heartbeat", stamp(view.heartbeat)], ["Last market-data scan", stamp(view.last_scan)],
    ["Last shortlist pass", stamp(view.last_shortlist_pass)], ["Daily shortlist slots", view.admission ? `${view.admission.used} / ${view.admission.limit}` : "—"],
    ["Shortlist status", view.admission?.reason || (view.admission ? `${view.admission.last_enqueued} added last pass` : "No active shortlist pass")],
    ["Monitored equities", view.monitored], ["Fresh equity quotes", view.fresh],
    ["Managed positions", view.managed_positions.map((item) => item.symbol + " · " + money(item.stop) + " stop").join(", ") || "None"],
    ["Next scan", view.next_scan ? stamp(view.next_scan * 1000) : "—"], ["Candidate queue", view.queue.map((row) => row.symbol).join(", ") || "Empty"],
    ["Active agents", Object.entries(view.active).map(([role, symbol]) => role + " · " + symbol).join(", ") || "Idle"],
    ["Last worker error", view.error || "—"]]);
  document.querySelector('[data-engine-action="scanner"]').textContent = view.settings.scan_paused ? "Resume scanner" : "Pause scanner";
  const events = activity.filter((item) => /agent|consensus|risk|protect|scan|candidate|autonomous|engine/.test(item.event));
  $("engine-events").replaceChildren(events.length ? makeTable(["Time IST", "Event", "Details"],
    events.map((item) => [stamp(item.created_at), item.event, JSON.stringify(item.detail)])) : empty("No engine activity recorded."));
}
$("engine-cloud-market").addEventListener("change", () => {
  $("engine-cloud-research").disabled = !Object.hasOwn(state.engine || {}, "allow_cloud_research_review") || !$("engine-cloud-market").checked;
});
$("engine-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!state.engine) return;
  const roles = all("[data-role]").filter((item) => item.value).map((item) => [item.dataset.role, item.value]);
  const models = all("[data-role-model]").filter((item) => item.value.trim()).map((item) => [item.dataset.roleModel, item.value.trim()]);
  const config = { ...state.engine, provider: $("engine-provider").value,
    agent_providers: Object.fromEntries(roles), agent_models: Object.fromEntries(models), scan_seconds: $("engine-interval").valueAsNumber,
    minimum_score: $("engine-minimum").valueAsNumber, shortlist: $("engine-shortlist").valueAsNumber,
    cooldown: $("engine-cooldown").valueAsNumber, timeout: $("engine-timeout").valueAsNumber,
    paper_slippage_bps: $("engine-paper-slippage").valueAsNumber, paper_impact_bps: $("engine-paper-impact").valueAsNumber,
    max_reviews_per_day: $("engine-max-reviews").valueAsNumber, clarification_rounds: $("engine-clarifications").valueAsNumber,
    allow_cloud_market_evidence: $("engine-cloud-market").checked };
  if (Object.hasOwn(state.engine, "allow_cloud_research_review")) {
    config.allow_cloud_research_review = $("engine-cloud-research").checked && config.allow_cloud_market_evidence;
  }
  if (Object.hasOwn(state.engine, "research_cloud_backup")) {
    config.research_cloud_backup = $("engine-research-backup").checked;
  }
  try {
    await api("engine", "PUT", config);
    text("engine-message", "Engine settings saved.");
    await refreshEngine(true);
  } catch (error) { text("engine-message", error.message); }
});
for (const control of all("[data-engine-action]")) {
  control.addEventListener("click", async () => {
    if (!state.engine) return;
    const action = control.dataset.engineAction;
    try {
      if (action === "reconnect") await api("upstox/connection/reconnect", "POST");
      else await api("engine", "PUT", { ...state.engine, scan_paused: !state.engine.scan_paused });
      await refreshEngine(false);
      text("engine-message", "Applied.");
    } catch (error) { text("engine-message", error.message); }
  });
}

async function readCandleFile(file) {
  if (!file) return undefined;
  if (file.size > 512_000) throw new Error("CSV exceeds 512 KB.");
  const lines = (await file.text()).trim().split(/\r?\n/);
  const columns = ["time", "open", "high", "low", "close"];
  if (lines.shift().toLowerCase().replaceAll(" ", "") !== columns.join(",")) {
    throw new Error("CSV header must be time,open,high,low,close.");
  }
  if (lines.length < 3 || lines.length > 5000) throw new Error("Supply between 3 and 5,000 bars.");
  return lines.map((line, index) => {
    const cells = line.split(",").map((value) => value.trim());
    if (cells.length !== columns.length || cells.some((cell) => !cell || !Number.isFinite(Number(cell)))) {
      throw new Error("Invalid numeric candle at CSV line " + (index + 2) + ".");
    }
    return Object.fromEntries(columns.map((key, position) => [key, Number(cells[position])]));
  });
}

let evaluations = [];

function showEvaluation(record) {
  if (!record) { definitions("walk-result", []); return; }
  const clock = (time) => stamp(time * 1000);
  const summary = (version) => `SMA ${version.window} · ${version.net_return_pct}% net · ${version.trades} trades · ${version.drawdown_pct}% drawdown`;
  definitions("walk-result", [["Source", record.source], ["Evaluation status", record.result.replaceAll("_", " ")],
    ["Development ends", clock(record.development_through)], ["Untouched holdout begins", clock(record.holdout_from)],
    ["Folds evaluated", record.folds.length], ["Champion holdout", summary(record.champion)],
    ["Challenger holdout", summary(record.challenger)], ["Challenger holdout charges", money(record.challenger.charges)],
    ["Challenger trade regimes", record.challenger.regimes.join(", ") || "Unavailable"],
    ["Deciding checks", record.reasons.join(". ") || "Passed configured shadow checks"], ["Cost assumptions", record.cost_assumptions],
    ["Coverage limit", record.provenance_limit]]);
}

async function walkHistory(select) {
  evaluations = await api("strategies/walk-forward");
  $("walk-history").replaceChildren(...evaluations.map((item) => {
    const option = node("option", `${item.symbol} · ${stamp(item.holdout_from * 1000)} · ${item.result.replaceAll("_", " ")}`);
    option.value = item.id;
    return option;
  }));
  if (select) $("walk-history").value = select;
  showEvaluation(evaluations.find((item) => item.id === $("walk-history").value));
}
$("walk-history").addEventListener("change", () => showEvaluation(evaluations.find((item) => item.id === $("walk-history").value)));
$("walk-forward").addEventListener("submit", async (event) => {
  event.preventDefault();
  const control = event.submitter;
  control.disabled = true;
  text("walk-message", "Loading daily bars and evaluating the chronological folds…");
  try {
    const result = await api("strategies/walk-forward", "POST", { symbol: $("walk-symbol").value.trim().toUpperCase(),
      start: $("walk-start").value, end: $("walk-end").value, min_trades: $("walk-trades").valueAsNumber,
      min_regimes: $("walk-regimes").valueAsNumber, max_drawdown_pct: $("walk-drawdown").valueAsNumber,
      spread_bps: $("walk-spread").valueAsNumber, slippage_bps: $("walk-slippage").valueAsNumber });
    await walkHistory(result.id);
    text("walk-message", "Shadow evaluation saved.");
  } catch (error) { text("walk-message", error.message); }
  finally { control.disabled = false; }
});

function renderBacktest(result, benchmark) {
  $("backtest-result").hidden = false;
  definitions("backtest-summary", [
    ["Data source", result.source],
    ["Bars", result.bars],
    ...(result.window_minutes ? [["Replay window", `${result.window_minutes} minutes from the first bar`]] : []),
    ["Ending marked equity", money(result.ending_equity)],
    ["Net return", percent(result.net_return_pct)],
    ["Gross P&L before costs", money(result.gross_pnl_before_costs)],
    ["Brokerage and statutory charges", money(result.charges)],
    ["Modeled execution friction", money(result.execution_friction)],
    ["Indicative liquidation equity", money(result.net_liquidation_equity)],
    ["Fee basis", { current: "Current tariff normalization", dated: "Dated exchange tariff", legacy: "Legacy 0.035%" }[result.fee_basis]],
    ["Buy-and-hold return", percent(benchmark.net_return_pct)],
    ["Maximum drawdown", percent(result.max_drawdown_pct)],
    ["Open units at end", result.open_quantity],
  ]);
  $("backtest-fills").replaceChildren(result.fills.length
    ? makeTable(["Time IST", "Side", "Quantity", "Price", "Fee"], result.fills.map((fill) =>
      [stamp(fill.time * 1000), fill.side, fill.quantity, money(fill.price), money(fill.fee)]))
    : empty("No strategy fills during this period."));
  if (state.equityChart) state.equityChart.remove();
  const chart = LightweightCharts.createChart($("backtest-chart"), { autoSize: true, ...chartColors() });
  state.equityChart = chart;
  const base = chart.addSeries(LightweightCharts.LineSeries, { color: css("--muted"), lineWidth: 1, title: "Buy & hold" });
  const strategy = chart.addSeries(LightweightCharts.LineSeries, { color: css("--accent"), lineWidth: 2, title: "Strategy" });
  base.setData(benchmark.equity);
  strategy.setData(result.equity);
  chart.timeScale().fitContent();
}

$("backtest-strategy").addEventListener("change", () => {
  $("backtest-window").disabled = $("backtest-strategy").value !== "sma";
});
$("backtest-product").addEventListener("change", () => { $("backtest-session-window").hidden = $("backtest-product").value !== "intraday"; });
$("backtest-symbol").addEventListener("change", () => { $("backtest-bse-label").hidden = !$("backtest-symbol").value.startsWith("BSE:"); });
$("backtest-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  $("run-backtest").disabled = true;
  $("backtest-result").hidden = true;
  text("backtest-message", "Running chronological backtest…");
  try {
    const request = {
      symbol: $("backtest-symbol").value,
      strategy: $("backtest-strategy").value,
      interval: $("backtest-interval").value,
      capital: $("backtest-capital").valueAsNumber,
      window: $("backtest-window").valueAsNumber,
      slippage_bps: $("backtest-slip").valueAsNumber,
      spread_bps: $("backtest-spread").valueAsNumber,
      impact_bps: $("backtest-impact").valueAsNumber,
      product: $("backtest-product").value,
      session_window_minutes: $("backtest-product").value === "intraday" && $("backtest-window-minutes").value
        ? $("backtest-window-minutes").valueAsNumber : null,
      fee_basis: $("backtest-fees").value,
      bse_fee_per_crore: $("backtest-bse-fee").value ? $("backtest-bse-fee").valueAsNumber : null,
      bars: await readCandleFile($("backtest-csv").files[0]),
      start: $("backtest-start").value || null,
      end: $("backtest-end").value || null,
    };
    const result = await api("backtests", "POST", request);
    const benchmark = request.strategy === "buy_hold" ? result
      : await api("backtests", "POST", { ...request, strategy: "buy_hold" });
    renderBacktest(result, benchmark);
    text("backtest-message", "Signals use bar close. Simulated fills use the next open, adjusted for configured spread, slippage and impact. Charges use the selected schedule.");
  } catch (error) { text("backtest-message", error.message); }
  finally { $("run-backtest").disabled = false; }
});

const brokerageForm = $("paper-costs-form");
brokerageForm.closest("details").addEventListener("toggle", async (event) => {
  if (!event.target.open) return;
  try {
    const plan = await api("paper-costs");
    for (const [key, value] of Object.entries(plan)) brokerageForm.elements[key].value = key.endsWith("_paise") ? value / 100 : value;
  } catch (error) { text("paper-costs-message", error.message); }
});
brokerageForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const plan = Object.fromEntries([...new FormData(brokerageForm)].map(([key, value]) =>
    [key, key.endsWith("_paise") ? Math.round(Number(value) * 100) : Number(value)]));
  try {
    await api("paper-costs", "PUT", plan);
    text("paper-costs-message", "Saved for new paper positions and subsequent backtests.");
  } catch (error) { text("paper-costs-message", error.message); }
});

async function start() {
  const updateClock = () => text("clock", clockFormat.format(new Date()) + " IST");
  updateClock();
  setInterval(updateClock, 1000);
  window.NexusStore?.registerPoller("overview", refreshOverview, 5000, ["overview"]);
  navigate();
  try {
    const [rows, config, dashboard, history] = await Promise.all([api("scanner"), api("preferences"), api("dashboard"), api("decisions")]);
    state.schema = config.schema.properties;
    state.saved = config.values;
    state.decisions = history;
    text("config-version", "SCHEMA V" + config.version);
    applyPreferences(config.values);
    renderSettings(config.values);
    renderDecisions();
    try { initialiseChart(); } catch (error) { $("chart").append(empty(error.message)); }
    connection(true, "Backend HTTP connected");
    renderAccount(dashboard);
    const routed = new URLSearchParams(location.search).get("symbol");
    state.externalSymbol = routed && /^(?:BSE:)?[A-Z0-9][A-Z0-9.&_-]{0,48}$/.test(routed) ? routed : null;
    state.symbol = state.externalSymbol || config.values.symbol;
    setRows(rows);
    selectSymbol(state.symbol, { prioritize: false });
    if (state.externalSymbol && state.page === "chart" && dashboard.quote_source !== "SIMULATED") {
      api("discovery/focus", "POST", { symbol: state.symbol }).catch(() => {});
    }
    window.dispatchEvent(new CustomEvent("nexus:view", { detail: { page: state.page, symbol: state.symbol, fixture: dashboard.quote_source === "SIMULATED" } }));
    api("system").then((sys) => {
      text("scanner-state", sys.last_error ? "Scanner error" : sys.session_scanner ?
        "Trading-session worker " + sys.session_scanner.toLowerCase() : sys.scanner_enabled ? "Fixture review enabled" : "Fixture review paused");
    }).catch(() => {});
    connectStream();
  } catch (error) {
    connection(false, "Backend setup unavailable");
    toast(error.message);
  }
}
start();
