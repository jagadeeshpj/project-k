import { displayLabel } from "./instrument-utils.js";

const $ = (id) => document.getElementById(id);
const form = $("holdings-form");
const selection = $("holdings-dataset");
const money = new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR" });
const dateTime = new Intl.DateTimeFormat("en-IN", { dateStyle: "medium", timeStyle: "short", timeZone: "Asia/Kolkata" });
const rupees = (paise) => paise == null ? "—" : money.format(paise / 100);
const date = (seconds) => seconds ? dateTime.format(new Date(seconds * 1000)) + " IST" : "—";
const pct = (value) => value == null ? "—" : `${value}%`;
let loadId = 0;
let refreshing = false;

function element(tag, content) {
  const node = document.createElement(tag);
  if (content != null) node.textContent = content;
  return node;
}

async function api(path, method = "GET", body) {
  const options = { method, cache: "no-store" };
  if (body !== undefined) {
    options.headers = { "Content-Type": "application/json" };
    options.body = JSON.stringify(body);
  }
  const response = await fetch("/api/" + path, options);
  const data = await response.json();
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Check the supplied fields.");
  return data;
}

function table(id, headers, rows, empty) {
  if (!rows.length) {
    const message = element("p", empty);
    message.className = "empty";
    $(id).replaceChildren(message);
    return;
  }
  const grid = element("table");
  const top = grid.createTHead().insertRow();
  for (const header of headers) {
    const cell = element("th", header);
    cell.scope = "col";
    top.append(cell);
  }
  const body = grid.createTBody();
  for (const cells of rows) {
    const row = body.insertRow();
    for (const value of cells) {
      const cell = row.insertCell();
      if (value instanceof Node) cell.append(value);
      else cell.textContent = value ?? "—";
    }
  }
  $(id).replaceChildren(grid);
}

function actions(row) {
  const group = element("div");
  group.className = "cluster";
  const edit = element("button", "Edit");
  edit.addEventListener("click", () => {
    $("holdings-editor").open = true;
    for (const name of ["symbol", "company", "quantity", "acquired_on", "thesis"]) form.elements[name].value = row[name] ?? "";
    form.elements.average_price.value = (row.average_paise / 100).toFixed(2);
    $("holding-symbol").focus();
  });
  const analyse = element("button", "Research");
  analyse.addEventListener("click", async () => {
    analyse.disabled = true;
    try {
      const result = await api("decisions/" + encodeURIComponent(row.symbol), "POST");
      if (!result.research_id) throw new Error("Focused research requires the Upstox market-data environment.");
      const url = new URL(location.href);
      url.searchParams.set("research", result.research_id);
      url.hash = "market-research";
      location.assign(url);
    } catch (error) { $("holdings-recorded-status").textContent = error.message; }
    finally { analyse.disabled = false; }
  });
  const remove = element("button", "Remove");
  remove.addEventListener("click", async () => {
    if (!await window.nexusConfirm("Remove holding", `Remove the recorded holding for ${row.symbol}?`)) return;
    remove.disabled = true;
    try {
      await api("holdings/recorded/" + encodeURIComponent(row.symbol), "DELETE");
      $("holdings-detail").hidden = true;
      $("holdings-recorded-status").textContent = "Recorded holding removed.";
      await load();
    } catch (error) { $("holdings-recorded-status").textContent = error.message; }
    finally { remove.disabled = false; }
  });
  group.append(edit, analyse, remove);
  return group;
}

function inspect(row) {
  const panel = $("holdings-detail");
  const header = element("div");
  header.className = "panel-head";
  const group = actions(row);
  const close = element("button", "Close");
  close.addEventListener("click", () => { panel.hidden = true; });
  group.append(close);
  header.append(element("h3", row.company ? `${row.symbol} · ${row.company}` : row.symbol), group);
  const metrics = element("div");
  metrics.className = "metrics live-metrics";
  for (const [key, value] of [["Acquired", row.acquired_on], ["Days held", row.holding_days],
    ["Invested", rupees(row.invested_paise)], ["Market mark", rupees(row.mark_paise)],
    ["Unrealized P&L", rupees(row.unrealized_paise)], ["Portfolio weight", pct(row.weight_pct)]]) {
    const box = element("div");
    box.append(element("span", key), element("strong", value ?? "—"));
    metrics.append(box);
  }
  const mark = row.mark_paise == null ? "Waiting for a market mark." : `${row.price_source} mark from ${date(row.price_at)}.`;
  panel.replaceChildren(header, metrics, element("p", mark), element("p", row.thesis || "No investment thesis saved."));
  panel.hidden = false;
}

function renderRecorded(summary) {
  $("holdings-invested").textContent = rupees(summary.invested_paise);
  $("holdings-value").textContent = rupees(summary.value_paise);
  $("holdings-marks").textContent = `${summary.marked} / ${summary.rows.length}`;
  const headers = ["Symbol", "Company", "Shares", "Avg. price", "Value", "Return", "Record"];
  table("holdings-recorded", headers, summary.rows.map((row) => {
    const symbol = element("button", displayLabel(row.symbol));
    symbol.setAttribute("aria-label", `View ${row.symbol} holding details`);
    symbol.addEventListener("click", () => inspect(row));
    return [symbol, row.company || "—", row.quantity, rupees(row.average_paise), rupees(row.value_paise),
      pct(row.return_pct), `${row.source === "CSV" ? "CSV import" : "Manual"} · protected`];
  }), "Add your holdings or import a CSV.");
}

function renderBroker(view, dataset) {
  const messages = {
    DISCONNECTED: "The Upstox connection is disconnected.", STATIC_IP_REQUIRED: "Register your static IP with Upstox and enable account access in Connection settings.",
    NOT_SYNCED: "Request a refresh to retrieve your account data.", SYNCED: "Broker snapshot retrieved.",
    FAILED: view.message || "The last account refresh failed.",
  };
  const status = [messages[view.status]];
  if (view.last_success) status.push(`Last successful refresh ${date(view.last_success)}.`);
  if (view.scope.page_number) status.push(`Equities · ${view.scope.start_date} to ${view.scope.end_date} · page ${view.scope.page_number}.`);
  $("holdings-broker-status").textContent = status.join(" ");
  $("holdings-refresh").disabled = refreshing || ["DISCONNECTED", "STATIC_IP_REQUIRED"].includes(view.status);
  if (view.rows == null) {
    $("holdings-broker").replaceChildren();
    return;
  }
  let headers;
  let rows;
  if (dataset === "funds") {
    headers = ["Available to trade", "Cash available", "Pledge available"];
    rows = view.rows.map((row) => [rupees(row.total_paise), rupees(row.cash_paise), rupees(row.pledge_paise)]);
  } else if (dataset === "holdings" || dataset === "positions") {
    headers = ["Exchange", "Symbol", "Company", "Product", "Quantity", "Avg. price", "Last price in broker snapshot", "Realized P&L"];
    rows = view.rows.map((row) => [row.exchange, displayLabel(row.symbol, row.exchange), row.company || "—", row.product || "—", row.quantity,
      rupees(row.average_paise), rupees(row.snapshot_mark_paise), rupees(row.realized_paise)]);
  } else {
    headers = ["Exchange", "Symbol", "Side", "Quantity", "Price", "Timestamp", "Status"];
    rows = view.rows.map((row) => [row.exchange, displayLabel(row.symbol, row.exchange), row.side, row.quantity, rupees(row.price_paise), row.timestamp, row.status]);
  }
  table("holdings-broker", headers, rows, "The last successful snapshot returned no rows for this view.");
}

async function load() {
  const id = ++loadId;
  const dataset = selection.value;
  const view = await api("holdings?dataset=" + dataset);
  if (id !== loadId) return;
  renderRecorded(view.recorded);
  renderBroker(view.broker, dataset);
}

function loadVisible() {
  if (window.NexusStore.getPage() === "holdings") load().catch((error) => { $("holdings-recorded-status").textContent = error.message; });
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  const values = Object.fromEntries(new FormData(form));
  values.quantity = Number(values.quantity);
  values.acquired_on ||= null;
  try {
    await api("holdings/recorded", "PUT", values);
    $("holdings-detail").hidden = true;
    $("holdings-recorded-status").textContent = "Holding saved.";
    form.reset();
    await load();
  } catch (error) { $("holdings-recorded-status").textContent = error.message; }
});

$("holdings-import-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const file = $("holdings-file").files[0];
  if (!file) return;
  if (!await window.nexusConfirm("Import holdings CSV", `Import ${file.name} as recorded holdings?`)) return;
  try {
    if (file.size > 384000) throw new Error("Choose a CSV under 384 KB.");
    const result = await api("holdings/recorded/import", "POST", { csv: await file.text() });
    $("holdings-detail").hidden = true;
    $("holdings-recorded-status").textContent = `${result.saved} holdings imported.`;
    event.target.reset();
    await load();
  } catch (error) { $("holdings-recorded-status").textContent = error.message; }
});

selection.addEventListener("change", () => {
  for (const control of document.querySelectorAll(".holdings-history")) control.hidden = selection.value !== "trades";
  $("holdings-broker").replaceChildren();
  loadVisible();
});

$("holdings-broker-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (refreshing) return;
  const params = new URLSearchParams();
  if (selection.value === "trades") {
    for (const [key, id] of [["start", "holdings-since"], ["end", "holdings-until"], ["page", "holdings-page"]]) {
      if ($(id).value) params.set(key, $(id).value);
    }
  }
  refreshing = true;
  $("holdings-refresh").disabled = true;
  $("holdings-broker-status").textContent = "Requesting the broker snapshot…";
  let failure;
  try { await api(`holdings/broker/${selection.value}/refresh?${params}`, "POST"); }
  catch (error) { failure = error.message; }
  finally {
    refreshing = false;
    try { await load(); }
    catch (error) { failure ||= error.message; }
    if (failure) $("holdings-broker-status").textContent = failure;
  }
});

window.addEventListener("hashchange", loadVisible);
loadVisible();
