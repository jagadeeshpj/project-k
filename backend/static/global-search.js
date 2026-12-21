import { displayLabel, registerInstruments } from "./instrument-utils.js";
import { WORKSPACE_LINKS } from "/assets/ws/ui.js";

const $ = (id) => document.getElementById(id);
const dialog = $("palette");
if (dialog && !dialog.querySelector(".palette-hint")) {
  const hint = document.createElement("div");
  hint.className = "palette-hint";
  hint.textContent = "Tip: Press ? for trader keyboard shortcuts \u00B7 G then H / D / R / P / A / S to jump";
  dialog.append(hint);
}
const input = $("palette-search");
const workspaces = $("palette-workspaces");
const instruments = $("palette-instruments");
const status = $("palette-status");
if (workspaces?.previousElementSibling) workspaces.previousElementSibling.textContent = "Go to workspace";
const more = $("palette-more");
let timer, controller, keyboardIndex = -1, listed = 0;
let target;
let opener;

function anchor(title, metadata, destination) {
  const link = document.createElement("a");
  link.className = "palette-choice";
  link.href = destination;
  const name = document.createElement("strong");
  name.textContent = title;
  link.append(name);
  if (metadata) {
    const description = document.createElement("small");
    description.textContent = metadata;
    link.append(description);
  }
  link.addEventListener("click", () => dialog.close());
  return link;
}

function options() { return [...dialog.querySelectorAll(".palette-choice")]; }

function highlight(index) {
  const choices = options();
  keyboardIndex = index;
  choices.forEach((choice, position) => choice.classList.toggle("keyboard-active", position === index));
  if (index >= 0) choices[index]?.scrollIntoView({ block: "nearest" });
}

async function equities(query, offset = 0) {
  controller = new AbortController();
  const signal = controller.signal;
  try {
    const response = await fetch(`/api/research/instruments?q=${encodeURIComponent(query)}&offset=${offset}`, { signal, cache: "no-store" });
    const data = await response.json();
    if (signal.aborted) return;
    if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Instrument catalog is unavailable.");
    registerInstruments(data.rows);
    const rows = data.rows.map((row) => {
      const wrapper = document.createElement("div"); wrapper.className = "palette-instrument-row";
      const watch = document.createElement("a"); watch.href = `/?watch=${encodeURIComponent(row.symbol)}#investment`;
      watch.textContent = "Add"; watch.title = `Add ${displayLabel(row.trading_symbol, row.exchange)} to a watchlist`;
      const choice = anchor(displayLabel(row.trading_symbol, row.exchange), `${row.name} · ${row.instrument_type} · ${row.isin}`,
        "#ai-research");
      choice.addEventListener("click", (event) => {
        if (target) event.preventDefault();
        // Field pickers keep their own target; a plain search selects the stock and opens the Research Terminal.
        window.dispatchEvent(new CustomEvent("nexus:instrument-picked", { detail: { target: target || "terminal", row } }));
      });
      wrapper.append(choice);
      if (!target) wrapper.append(watch);
      return wrapper;
    });
    if (offset) instruments.append(...rows);
    else instruments.replaceChildren(...rows);
    listed = offset + rows.length;
    more.hidden = listed >= data.total;
    highlight(-1);
    status.textContent = !data.total ? "No matching instruments in the NSE/BSE equity catalog."
      : `Showing ${listed} of ${data.total.toLocaleString("en-IN")} matches`;
  } catch (error) {
    if (!signal.aborted) status.textContent = error.message;
  }
}

function search() {
  clearTimeout(timer);
  controller?.abort();
  const query = input.value.trim();
  const links = [...WORKSPACE_LINKS];
  links.push(
    ["Settings: Market Data", "#settings/market-data"],
    ["Settings: AI Providers", "#settings/ai-providers"],
    ["Settings: Trading & Risk", "#settings/trading-risk"],
    ["Settings: Notifications", "#settings/notifications"],
    ["Settings: System & Recovery", "#settings/system-recovery"],
    ["Opportunity Radar", "#discover"], ["Order Flow Intelligence", "#discover/order-flow"], ["Order Blocks", "#discover/order-blocks"],
    ["Research Terminal", "#ai-research"], ["Portfolio Guardian", "#portfolio"], ["Decision Centre", "#activity"],
    ["Holds & Blocks", "#activity/holds-blocks"], ["Alerts", "#activity/alerts"], ["Trades", "#activity/trades"], ["Sessions", "#activity/sessions"],
    ["NEXUS AI Buddy", "#buddy-drawer"], ["Compact Monitor (pop-out)", "/?compact=1#monitor"], ["Recovery and safe shutdown", "#recovery"]);
  workspaces.replaceChildren(...(target ? [] : links).filter(([name]) => name.toLowerCase().includes(query.toLowerCase()))
    .map(([name, path]) => anchor(name, "", path)));
  instruments.replaceChildren();
  more.hidden = true;
  listed = 0;
  highlight(-1);
  status.textContent = query.length < 2 ? "Enter at least two characters to search NSE and BSE equities." : "Searching the official instrument catalog…";
  if (query.length >= 2) timer = setTimeout(() => { equities(query); secondaryResults(query); }, 240);
}

async function secondaryResults(query) {
  const q = query.toLowerCase();
  const extra = [];
  const fetchSafe = async (p) => { try { const r = await fetch(`/api/${p}`, { cache: "no-store" }); return r.ok ? r.json() : null; } catch { return null; } };
  const [wls, decs, pos, alerts] = await Promise.all([
    fetchSafe("watchlists"), fetchSafe("decision-centre/list"),
    fetchSafe("guardian/positions"), fetchSafe("order-flow/alerts?limit=25"),
  ]);
  for (const w of Array.isArray(wls) ? wls : []) {
    if (String(w.name || "").toLowerCase().includes(q)) extra.push([`Watchlist: ${w.name}`, `${w.members ?? 0} members`, "#discover/watchlist"]);
  }
  for (const d of Array.isArray(decs) ? decs.slice(0, 30) : []) {
    if (`${d.symbol} ${d.action}`.toLowerCase().includes(q)) extra.push([`Decision: ${d.symbol} (${d.action})`, `Score ${d.score ?? "—"}`, "#activity/decisions"]);
  }
  for (const o of [...(pos?.pending_orders || []), ...(pos?.today_trades || [])].slice(0, 20)) {
    if (`${o.symbol} ${o.side}`.toLowerCase().includes(q)) extra.push([`Paper order: ${o.side} ${o.symbol}`, `${o.state || "SIMULATED FILL"}`, "#portfolio/positions"]);
  }
  for (const a of (alerts?.alerts || []).slice(0, 20)) {
    if (`${a.symbol} ${a.alert_type} ${a.reason}`.toLowerCase().includes(q)) extra.push([`Alert: ${a.symbol} ${String(a.alert_type || "").replaceAll("_", " ")}`, a.reason || "", "#activity/alerts"]);
  }
  if (extra.length) workspaces.append(...extra.slice(0, 12).map(([t, m, h]) => anchor(t, m, h)));
}

function open(field = null) {
  if (!dialog.open) opener = document.activeElement;
  if (dialog.open || $("confirm").open) return;
  input.value = "";
  target = field;
  dialog.showModal();
  input.focus();
  search();
}

$("search-open").addEventListener("click", () => open());
document.addEventListener("click", (event) => {
  const control = event.target.closest("[data-instrument-target]");
  if (control) open(control.dataset.instrumentTarget);
});
input.addEventListener("input", search);
more.addEventListener("click", async () => {
  more.disabled = true;
  await equities(input.value.trim(), listed);
  more.disabled = false;
});
input.addEventListener("keydown", (event) => {
  if (event.key === "Escape") {
    event.preventDefault();
    dialog.close();
    return;
  }
  const choices = options();
  if (!choices.length) return;
  if (event.key === "ArrowDown" || event.key === "ArrowUp") {
    event.preventDefault();
    const next = event.key === "ArrowDown" ? keyboardIndex + 1 : keyboardIndex < 0 ? choices.length - 1 : keyboardIndex - 1;
    highlight((next + choices.length) % choices.length);
  } else if (event.key === "Enter") {
    event.preventDefault();
    (choices[keyboardIndex] || choices[0]).click();
  }
});
dialog.addEventListener("close", () => {
  clearTimeout(timer);
  controller?.abort();
  (opener?.isConnected ? opener : $("search-open")).focus({ preventScroll: true });
});
window.addEventListener("keydown", (event) => {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") {
    event.preventDefault();
    open();
  }
});
