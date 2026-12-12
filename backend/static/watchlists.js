import { displayLabel } from "./instrument-utils.js";

const $ = (id) => document.getElementById(id);
const selected = $("watchlist-choice");
const edit = $("watchlist-edit");
const add = $("watchlist-member-form");
const price = new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR" });
const date = new Intl.DateTimeFormat("en-IN", { dateStyle: "medium", timeStyle: "short", timeZone: "Asia/Kolkata" });
const parameters = new URLSearchParams(location.search);
let current, revision = 0;

function node(tag, text) {
  const item = document.createElement(tag);
  if (text != null) item.textContent = text;
  return item;
}

async function request(path, method = "GET", data) {
  const options = { method, cache: "no-store" };
  if (data !== undefined) { options.headers = { "Content-Type": "application/json" }; options.body = JSON.stringify(data); }
  const response = await fetch("/api/watchlists" + path, options);
  const payload = await response.json();
  if (!response.ok) throw new Error(typeof payload.detail === "string" ? payload.detail : "Check the watchlist fields.");
  return payload;
}

const message = (text) => { $("watchlist-message").textContent = text; };

function drawMembers(items) {
  const table = node("table");
  const head = table.createTHead().insertRow();
  for (const label of ["Instrument", "Price", "Move", "Observed", "Added", "Reason", "Thesis", "Actions"]) {
    const th = node("th", label); th.scope = "col"; head.append(th);
  }
  const body = table.createTBody();
  for (const item of items) {
    const row = body.insertRow();
    const link = node("a", displayLabel(item.trading_symbol, item.exchange));
    link.href = `/?symbol=${encodeURIComponent(item.symbol)}#chart`;
    row.insertCell().append(link);
    const observed = item.observed_at == null ? null : date.format(new Date(item.observed_at * 1000)) + ` IST · ${item.quote_source}`;
    const added = date.format(new Date(item.added_at.replace(" ", "T") + "Z"));
    for (const text of [item.price == null ? null : price.format(item.price), item.change_pct == null ? null : `${item.change_pct}%`,
      observed, added, item.added_reason, item.thesis]) row.insertCell().textContent = text || "—";
    const buttons = node("div"); buttons.className = "cluster";
    const modify = node("button", "Edit note");
    modify.addEventListener("click", () => { for (const key of ["symbol", "added_reason", "thesis"]) add.elements[key].value = item[key] ?? ""; add.elements.added_reason.focus(); });
    const remove = node("button", "Remove");
    remove.addEventListener("click", async () => {
      if (!await window.nexusConfirm("Remove instrument", `Remove ${item.trading_symbol} from this watchlist?`)) return;
      try { await request(`/${item.watchlist_id}/members/${encodeURIComponent(item.instrument_key)}`, "DELETE"); await open(item.watchlist_id); }
      catch (error) { message(error.message); }
    });
    buttons.append(modify, remove); row.insertCell().append(buttons);
  }
  if (items.length) {
    $("watchlist-members").replaceChildren(table);
  } else {
    const empty = node("p", "No saved instruments.");
    empty.className = "empty";
    $("watchlist-members").replaceChildren(empty);
  }
}

async function open(id) {
  const generation = ++revision;
  const value = id ? await request("/" + id) : null;
  if (generation !== revision) return;
  current = value;
  edit.reset(); add.reset();
  $("watchlist-remove").hidden = !value;
  $("watchlist-import-shortlist").disabled = !value;
  $("watchlist-save").textContent = value ? "Save watchlist" : "Create watchlist";
  add.hidden = !value;
  if (value) for (const field of ["name", "description", "list_type"]) edit.elements[field].value = value[field];
  add.elements.symbol.value = parameters.get("watch") || "";
  drawMembers(value?.members || []);
}

async function load(id = selected.value) {
  const lists = await request("");
  const options = lists.map((row) => { const option = node("option", `${row.name} (${row.members})`); option.value = row.id; return option; });
  const blank = node("option", "New watchlist"); blank.value = "";
  selected.replaceChildren(blank, ...options);
  selected.value = id;
  if (!selected.value && lists.length && (parameters.has("watch") || parameters.has("shortlist"))) selected.value = lists[0].id;
  await open(selected.value);
  if (parameters.has("watch") || parameters.has("shortlist")) $("watchlists-panel").scrollIntoView({ block: "start" });
}

selected.addEventListener("change", () => open(selected.value).catch((error) => message(error.message)));
edit.addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    const body = Object.fromEntries(new FormData(edit));
    const saved = await request(current ? "/" + current.id : "", current ? "PUT" : "POST", body);
    message("Watchlist saved."); await load(saved.id);
  } catch (error) { message(error.message); }
});
add.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!current) return;
  try { await request(`/${current.id}/members`, "POST", Object.fromEntries(new FormData(add))); message("Instrument saved."); await load(current.id); }
  catch (error) { message(error.message); }
});
$("watchlist-remove").addEventListener("click", async () => {
  if (!current || !await window.nexusConfirm("Delete watchlist", `Delete ${current.name}${current.members.length ? " and its instruments" : ""}?`)) return;
  try { await request(`/${current.id}?confirm=true`, "DELETE"); message("Watchlist deleted."); await load(""); }
  catch (error) { message(error.message); }
});
$("watchlist-import-shortlist").addEventListener("click", async () => {
  if (!current || !parameters.has("shortlist")) return;
  try {
    const result = await request(`/${current.id}/research/${encodeURIComponent(parameters.get("shortlist"))}`, "POST");
    message(`${result.added} provisional research candidates added.`); await load(current.id);
  } catch (error) { message(error.message); }
});
function onView() {
  if (window.NexusStore.getPage() !== "investment") return;
  $("watchlist-import-shortlist").hidden = !parameters.has("shortlist");
  const controls = [...edit.elements, selected];
  for (const control of controls) control.disabled = true;
  load().catch((error) => message(error.message)).finally(() => {
    for (const control of controls) control.disabled = false;
  });
}
window.addEventListener("hashchange", onView);
onView();
