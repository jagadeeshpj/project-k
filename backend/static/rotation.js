import { displayLabel } from "./instrument-utils.js";

const $ = (id) => document.getElementById(id);
const form = $("rotation-form");
const status = $("rotation-status");
const history = $("rotation-history");
const source = form.elements.source;
const submit = form.querySelector("button");
const amount = new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR" });
const time = new Intl.DateTimeFormat("en-IN", { timeStyle: "short", timeZone: "Asia/Kolkata" });
const states = { EXIT_RESERVED: "Awaiting approval to sell", PROCEEDS_RESERVED: "Sale confirmed · validating replacement",
  COMPLETED: "Completed", CANCELLED: "Cancelled" };
let sessionId, positions = [], requestId, refreshing = false, submitting = false;

async function api(path = "", payload) {
  const options = { cache: "no-store" };
  if (payload) Object.assign(options, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
  const response = await fetch("/api/portfolio/rotations" + path, options);
  const data = await response.json();
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Check the rotation inputs.");
  return data;
}

function updateControls() {
  const position = positions.find((row) => row.symbol === source.value);
  form.elements.quantity.max = position?.quantity ?? 1;
  submit.disabled = submitting || !position;
  source.disabled = !positions.length;
}

function render(rows) {
  if (!rows.length) { history.replaceChildren(); return; }
  const table = document.createElement("table");
  const header = table.createTHead().insertRow();
  for (const name of ["Position", "Replacement", "Shares", "Status", "Confirmed proceeds", "Reserved cash", "Orders", "Details"]) {
    const cell = document.createElement("th"); cell.scope = "col"; cell.textContent = name; header.append(cell);
  }
  const body = table.createTBody();
  for (const item of rows) {
    const row = body.insertRow();
    for (const value of [displayLabel(item.source_symbol), displayLabel(item.replacement_symbol), item.quantity,
      states[item.status] ?? item.status, amount.format(item.proceeds / 100), amount.format(item.reserved_paise / 100),
      [item.exit_order, item.entry_order].filter(Boolean).map((id) => `#${id}`).join(" → ") || "—"]) row.insertCell().textContent = value;
    const details = row.insertCell();
    const comparison = item.comparison;
    details.textContent = item.reason ?? (comparison
      ? `${comparison.samples} paired sessions · Lower-quartile modeled advantage ${amount.format(comparison.worst_quartile_advantage_paise / 100)}`
      : `Expires ${time.format(new Date(item.expires * 1000))} IST`);
    if (item.status === "EXIT_RESERVED" || item.status === "PROCEEDS_RESERVED") {
      const button = document.createElement("button");
      button.type = "button"; button.textContent = "Cancel";
      button.addEventListener("click", async () => {
        if (!await window.nexusConfirm("Cancel rotation", "Cancel this paper rotation? Any confirmed sale stays in the journal.")) return;
        button.disabled = true;
        try { await api(`/${item.id}/cancel`, { version: item.version }); await refresh(); }
        catch (error) { status.textContent = error.message; button.disabled = false; }
      });
      details.append(" ", button);
    }
  }
  history.replaceChildren(table);
}

async function refresh() {
  if (refreshing || document.documentElement.dataset.nexusView !== "portfolio") return;
  refreshing = true;
  try {
    const report = await api();
    const previous = source.value;
    sessionId = report.session_id;
    positions = report.eligible_positions;
    source.replaceChildren(...positions.map((p) => new Option(`${displayLabel(p.symbol)} · ${p.quantity} shares`, p.symbol)));
    if (positions.some((p) => p.symbol === previous)) source.value = previous;
    updateControls();
    render(report.rotations);
    if (!positions.length) status.textContent = "Requires a managed intraday position in the current paper session, buy and sell permission, and at least 30 minutes before wind-down.";
    else if (!report.rotations.length) status.textContent = "No paper rotations recorded.";
  } catch (error) { status.textContent = error.message; }
  finally { refreshing = false; }
}

form.addEventListener("input", () => { requestId = null; updateControls(); });
form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!sessionId || !source.value || submitting) return;
  if (!await window.nexusConfirm("Authorize rotation", "Authorize this paper rotation? The engine may sell the reserved shares and spend the confirmed proceeds after independent approval.")) return;
  submitting = true; updateControls();
  try {
    requestId ??= crypto.randomUUID();
    await api("", { id: requestId, session_id: sessionId, source_symbol: source.value,
      replacement_symbol: form.elements.replacement.value, quantity: form.elements.quantity.valueAsNumber });
    status.textContent = "Rotation authorized. Waiting for the scanner and specialist review.";
    requestId = null;
    await refresh();
  } catch (error) { status.textContent = error.message; }
  finally { submitting = false; updateControls(); }
});

$("rotation-refresh").addEventListener("click", refresh);
window.addEventListener("nexus:view", refresh);
if (window.NexusStore) window.NexusStore.registerPoller("rotation", refresh, 10_000, ["portfolio"]);
else setInterval(refresh, 10_000);
