const $ = (id) => document.getElementById(id);
const form = $("trend-form");
const reading = $("trend-reading");
const status = $("trend-message");
const badge = $("trend-verdict");
const formats = new Intl.NumberFormat("en-IN", { maximumFractionDigits: 2 });
let request;

function clear() {
  request?.abort();
  badge.textContent = "";
  status.textContent = "";
  reading.replaceChildren();
}

function follow(symbol) {
  if (!symbol || form.elements.symbol.value === symbol) return;
  form.elements.symbol.value = symbol;
  clear();
}

window.addEventListener("nexus:view", ({ detail }) => follow(detail.symbol));
window.addEventListener("nexus:instrument", ({ detail }) => follow(detail));
form.addEventListener("input", clear);

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  clear();
  const controller = new AbortController();
  request = controller;
  const symbol = form.elements.symbol.value.trim().toUpperCase();
  const query = new URLSearchParams({ symbol, exchange: symbol.startsWith("BSE:") ? "BSE" : "NSE", side: form.elements.side.value });
  status.textContent = "Loading completed bars…";
  try {
    const response = await fetch("/api/scanner/trend-alignment?" + query, { signal: controller.signal, cache: "no-store" });
    const report = await response.json();
    if (controller.signal.aborted) return;
    if (!response.ok) throw new Error(typeof report.detail === "string" ? report.detail : "Trend data unavailable.");
    badge.textContent = report.overall.replaceAll("_", " ");
    const grid = document.createElement("table");
    const header = grid.createTHead().insertRow();
    for (const label of ["Timeframe", "Nifty 50", report.sector.name || "Sector", "Stock", "Your trade"]) {
      const cell = document.createElement("th");
      cell.textContent = label;
      cell.scope = "col";
      header.append(cell);
    }
    const body = grid.createTBody();
    for (const frame of ["weekly", "daily", "hourly"]) {
      const row = body.insertRow();
      row.insertCell().textContent = frame[0].toUpperCase() + frame.slice(1);
      for (const group of ["nifty", "sector", "stock"]) {
        const data = report[group][frame];
        const cell = row.insertCell();
        cell.className = ({ UPTREND: "up", PULLBACK: "up", DOWNTREND: "down", SIDEWAYS: "trend-sideways" })[data.state] || "muted";
        cell.textContent = data.state === "INSUFFICIENT_DATA" ? "Need more data" : data.state.replaceAll("_", " ");
        if (data.ma != null) cell.title = `Close ${formats.format(data.close)} · SMA ${formats.format(data.ma)} · ${new Date(data.observed_at * 1000).toLocaleString("en-IN", { timeZone: "Asia/Kolkata" })} IST`;
      }
      row.insertCell().textContent = report.trade_direction_suggested;
    }
    reading.replaceChildren(grid);
    status.textContent = report.data_warnings.join(" ");
  } catch (error) {
    if (!controller.signal.aborted) status.textContent = error.message;
  }
});
