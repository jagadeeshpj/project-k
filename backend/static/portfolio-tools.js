import { displayLabel } from "./instrument-utils.js";

const $ = (id) => document.getElementById(id);
const money = new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR" });
const rupees = (paise) => paise == null ? "Unavailable" : money.format(Number(paise) / 100);
const range = $("journal-range");
const stress = $("stress-form");
const today = new Date().toLocaleDateString("sv-SE", { timeZone: "Asia/Kolkata" });
range.elements.from.value = today.slice(0, 7) + "-01";
range.elements.to.value = today;

function pairs(id, rows) {
  $(id).replaceChildren(...rows.flatMap(([name, value]) => {
    const label = document.createElement("span"); label.textContent = name;
    const reading = document.createElement("strong"); reading.textContent = value ?? "—";
    return [label, reading];
  }));
}

function table(id, headings, rows) {
  $(id).replaceChildren();
  if (!rows.length) return;
  const grid = document.createElement("table");
  const head = grid.createTHead().insertRow();
  for (const title of headings) { const label = document.createElement("th"); label.textContent = title; label.scope = "col"; head.append(label); }
  const body = grid.createTBody();
  for (const values of rows) { const row = body.insertRow(); for (const value of values) row.insertCell().textContent = value ?? "—"; }
  $(id).append(grid);
}

async function request(path, options = {}) {
  const response = await fetch("/api/portfolio/" + path, { cache: "no-store", ...options });
  const body = await response.json();
  if (!response.ok) throw new Error(typeof body.detail === "string" ? body.detail : "Check the selected fields.");
  return body;
}

function dates() { return new URLSearchParams(new FormData(range)); }

range.addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    const report = await request("performance-mirror?" + dates());
    const value = report.summary;
    pairs("mirror-summary", [["Closed positions", report.trades_analyzed], ["Exit fills", value.total_trades],
      ["Sample confidence", report.confidence.toLowerCase()], ["Net realized", rupees(value.net_pnl_paise)],
      ["Gross realized", rupees(value.gross_pnl_paise)], ["Charges paid", rupees(value.charges_paise)],
      ["Win rate", value.win_rate_pct == null ? "—" : `${value.win_rate_pct}%`], ["Expectancy", rupees(value.expectancy_paise)],
      ["Average win", rupees(value.average_win_paise)], ["Average loss", rupees(value.average_loss_paise)]]);
    table("mirror-slices", ["Strategy", "Trades", "Net P&L"], Object.entries(report.by_strategy).map(([name, item]) => [name, item.total_trades, rupees(item.net_pnl_paise)]));
    table("mirror-windows", ["Entry window (IST)", "Closed positions", "Win rate", "Average net"], report.by_time_of_day.map((item) => [
      item.window, item.trades, item.insufficient ? "Need more trades" : `${item.win_rate_pct}%`, rupees(item.average_net_paise)]));
    table("mirror-what-if", ["Historical filter", "Excluded", "Net if excluded", "Difference"], report.what_if.map((item) => [
      item.description, item.trades_excluded, rupees(item.counterfactual_pnl_paise), rupees(item.improvement_paise)]));
    table("mirror-fills", ["Recent fill", "Instrument", "Side", "Quantity", "Price", "Net P&L"], report.last_fills.map((row) => [
      `${row.date} ${row.time_ist} IST`, displayLabel(row.symbol, row.exchange), row.side, row.quantity, `₹${row.price_rs}`, rupees(row.net_pnl_paise)]));
    $("mirror-message").textContent = report.data_warnings.join(" ");
  } catch (error) { $("mirror-message").textContent = error.message; }
});
$("journal-download").addEventListener("click", async () => {
  if (!range.reportValidity()) return;
  try {
    const query = dates(); query.set("format", "csv");
    const result = await fetch("/api/portfolio/journal/export?" + query, { cache: "no-store" });
    if (!result.ok) throw new Error((await result.json()).detail || "Journal export unavailable.");
    const href = URL.createObjectURL(await result.blob());
    const link = document.createElement("a"); link.href = href;
    link.download = `nexus-journal-${range.elements.to.value.slice(0, 7).replace("-", "")}.csv`;
    link.click(); setTimeout(() => URL.revokeObjectURL(href), 1000);
  } catch (error) { $("mirror-message").textContent = error.message; }
});

stress.elements.scenario.addEventListener("change", () => {
  const scenario = stress.elements.scenario.value;
  $("stress-percent").hidden = !["sector_drop", "custom"].includes(scenario);
  $("stress-sector").hidden = scenario !== "sector_drop";
});
stress.addEventListener("submit", async (event) => {
  event.preventDefault();
  const { scenario, sector, custom_pct } = Object.fromEntries(new FormData(stress));
  const payload = { scenario, ...(scenario === "sector_drop" ? { sector, custom_pct } : scenario === "custom" ? { custom_pct } : {}) };
  try {
    const report = await request("stress-test", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
    pairs("stress-summary", [["Current equity", rupees(report.current_equity)], ["Stressed equity", rupees(report.stressed_equity)],
      ["Change in value", report.equity_loss == null ? "Unavailable" : rupees(-report.equity_loss)], ["Scenario", report.scenario_description]]);
    table("stress-positions", ["Instrument", "Sector", "Current value", "Stressed value", "Loss"], report.positions.map((row) => [displayLabel(row.symbol),
      row.sector, rupees(row.current_value), rupees(row.stressed_value), rupees(row.loss)]));
    $("stress-message").textContent = [report.assumptions, ...report.data_warnings].join(" ");
  } catch (error) { $("stress-message").textContent = error.message; }
});
