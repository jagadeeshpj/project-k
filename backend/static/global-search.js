import { displayLabel, registerInstruments } from "./instrument-utils.js";
import { WORKSPACE_LINKS } from "/assets/ws/ui.js";

const $ = (id) => document.getElementById(id);
const dialog = $("palette");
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
        "#research-terminal");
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
  links.push(["Classic: Overview", "#overview"], ["Classic: AI Command Center", "#ai-center"], ["Classic: Research Studio", "#research-studio"],
    ["Classic: Portfolio & Analytics", "#portfolio"], ["Agent review", "#agents"], ["AI Router", "#ai-router"], ["Market Scanner", "#scanner"],
    ["Session controls", "#session"], ["Performance & Stress", "#performance"], ["Backtest Laboratory", "#research"], ["My Holdings", "#holdings"],
    ["NEXUS AI Buddy", "#buddy"], ["Investment & IPOs", "#investment"], ["Corporate Intelligence", "#intelligence"],
    ["Corporate Intelligence settings", "#intelligence-settings"], ["Notifications", "#notifications"], ["Recovery and safe shutdown", "#recovery"]);
  workspaces.replaceChildren(...(target ? [] : links).filter(([name]) => name.toLowerCase().includes(query.toLowerCase()))
    .map(([name, path]) => anchor(name, "", path)));
  instruments.replaceChildren();
  more.hidden = true;
  listed = 0;
  highlight(-1);
  status.textContent = query.length < 2 ? "Enter at least two characters to search NSE and BSE equities." : "Searching the official instrument catalog…";
  if (query.length >= 2) timer = setTimeout(() => equities(query), 240);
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
