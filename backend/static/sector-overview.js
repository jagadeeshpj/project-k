const $ = (id) => document.getElementById(id);
const status = $("sector-overview-status");
const tiles = $("sector-tiles");
const reset = $("sector-clear");
const constituents = $("sector-constituents");
const prices = new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR" });
let active = "", sectors = [], autoAttempted = false;

function members() {
  const sector = sectors.find((item) => item.sector === active);
  constituents.hidden = !sector;
  if (!sector) { constituents.replaceChildren(); return; }
  const table = document.createElement("table");
  const caption = table.createCaption();
  caption.textContent = `${sector.sector} · ${sector.members.length} of ${sector.instrument_count} observed listings`;
  const header = table.createTHead().insertRow();
  for (const label of ["Instrument", "Observed price", "Move", "Volume"]) {
    const cell = document.createElement("th");
    cell.scope = "col";
    cell.textContent = label;
    header.append(cell);
  }
  const body = table.createTBody();
  for (const item of sector.members) {
    const row = body.insertRow();
    const symbol = document.createElement("a");
    symbol.textContent = item.symbol;
    symbol.href = `/?symbol=${encodeURIComponent(item.symbol)}#chart`;
    row.insertCell().append(symbol);
    row.insertCell().textContent = item.price == null ? "—" : prices.format(item.price);
    row.insertCell().textContent = `${item.change_pct.toFixed(2)}%`;
    row.insertCell().textContent = item.volume == null ? "—" : item.volume.toLocaleString("en-IN");
  }
  constituents.replaceChildren(table);
}

function select(sector) {
  active = sector;
  reset.hidden = !sector;
  for (const tile of tiles.querySelectorAll("button")) tile.setAttribute("aria-pressed", String(tile.dataset.sector === sector));
  window.dispatchEvent(new CustomEvent("nexus:sector", { detail: sector }));
  members();
}
reset.addEventListener("click", () => select(""));
const classify = $("sector-classify");
const classificationStatus = $("sector-classify-status");
async function refreshData() {
  if (classify.disabled) return;
  classify.disabled = true;
  classificationStatus.hidden = false;
  classificationStatus.textContent = "Loading sector labels and completed quotes from Upstox…";
  try {
    const response = await fetch("/api/scanner/sector-summary/refresh", { method: "POST", cache: "no-store" });
    const result = await response.json();
    if (!response.ok) throw new Error(typeof result.detail === "string" ? result.detail : "Classification unavailable.");
    if (!Number.isInteger(result.completed_quotes)) throw new Error("The running backend needs to reload the sector data update.");
    classificationStatus.textContent = [`${result.classified} new sector labels`, `${result.completed_quotes} completed quotes`,
      ...result.data_warnings].join(" · ");
    await refresh();
  } catch (error) { classificationStatus.textContent = error.message; }
  finally { classify.disabled = false; }
}
classify.addEventListener("click", () => { autoAttempted = true; refreshData(); });

async function refresh() {
  if (window.NexusStore.getPage() !== "scanner") return;
  try {
    const response = await fetch("/api/scanner/sector-summary", { cache: "no-store" });
    if (!response.ok) throw new Error("Sector coverage is unavailable.");
    const report = await response.json();
    const stamp = report.observed_at ? new Intl.DateTimeFormat("en-IN", { timeStyle: "medium", timeZone: "Asia/Kolkata" })
      .format(new Date(report.observed_at * 1000)) : null;
    const scope = report.source === "LIVE" ? "Fresh observed quotes"
      : report.source === "COMPLETED_CLOSE" ? `Completed session closes · ${report.reference_date}`
      : report.source === "LAST_SESSION" ? `Last recorded session · ${report.reference_date}` : "";
    status.textContent = [scope, stamp ? `As of ${stamp} IST` : "", report.unclassified ? `${report.unclassified} unclassified instruments` : "", ...report.data_warnings].filter(Boolean).join(" · ");
    sectors = report.rows;
    tiles.replaceChildren(...sectors.map((row) => {
      const button = document.createElement("button");
      button.type = "button";
      button.className = row.avg_change_pct > 0 ? "sector-gain" : row.avg_change_pct < 0 ? "sector-loss" : "";
      button.dataset.sector = row.sector;
      button.setAttribute("aria-pressed", String(active === row.sector));
      const name = document.createElement("strong"); name.textContent = row.sector;
      const summary = document.createElement("span"); summary.textContent = `${row.avg_change_pct}% · ${row.advancing} up / ${row.declining} down`;
      const coverage = document.createElement("small");
      coverage.textContent = `${row.instrument_count} instruments · ${row.total_volume == null ? "Volume incomplete" : row.total_volume.toLocaleString("en-IN") + " shares"}`;
      button.append(name, summary, coverage);
      button.addEventListener("click", () => select(row.sector === active ? "" : row.sector));
      return button;
    }));
    if (active && !sectors.some((row) => row.sector === active)) select("");
    else members();
    if (!sectors.length && report.can_auto_refresh && !autoAttempted) {
      autoAttempted = true;
      await refreshData();
    }
  } catch (error) { status.textContent = error.message; }
}
window.addEventListener("hashchange", refresh);
if (window.NexusStore) window.NexusStore.registerPoller("sector-overview", refresh, 60_000, ["scanner"]);
else setInterval(refresh, 60_000);
refresh();
