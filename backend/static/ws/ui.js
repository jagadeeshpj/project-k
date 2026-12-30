// Shared helpers for redesign workspaces. Frozen contract: lanes may ADD exports (lane 1 only), never change these.
import { read, NexusStore } from "/assets/nexus-store.js";

export { read, NexusStore };

// h("div", {class: "x", onclick: fn}, child, "text") — strings become text nodes (never innerHTML).
export function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k.startsWith("on") && typeof v === "function") el.addEventListener(k.slice(2), v);
    else if (k === "dataset") Object.assign(el.dataset, v);
    else el.setAttribute(k, v === true ? "" : String(v));
  }
  for (const c of children.flat(Infinity)) if (c != null && c !== false) el.append(c instanceof Node ? c : String(c));
  return el;
}

export const fmtNum = (v, d = 2) => (v == null || Number.isNaN(+v) ? "—" : (+v).toLocaleString("en-IN", { minimumFractionDigits: d, maximumFractionDigits: d }));
export const fmtPct = (v, d = 2) => (v == null || Number.isNaN(+v) ? "—" : `${+v > 0 ? "+" : ""}${(+v).toFixed(d)}%`);
export const fmtMoney = (v) => {
  if (v == null || Number.isNaN(+v)) return "—";
  const n = +v;
  return n < 0 ? `-₹${fmtNum(Math.abs(n), 2)}` : `₹${fmtNum(n, 2)}`;
};
export function fmtTime(v) {
  if (!v) return "—";
  const d = new Date(typeof v === "number" && v < 1e12 ? v * 1000 : v);
  return Number.isNaN(d.getTime()) ? String(v) : d.toLocaleString("en-IN", { hour12: false });
}
const IST_TZ = "Asia/Kolkata";
export function fmtUpdated(v = Date.now(), label = "Updated") {
  if (v == null || v === "") return `${label} —`;
  const d = v instanceof Date ? v : new Date(typeof v === "number" && v < 1e12 ? v * 1000 : v);
  if (Number.isNaN(d.getTime())) return `${label} —`;
  const nowDay = new Date().toLocaleDateString("en-CA", { timeZone: IST_TZ });
  const day = d.toLocaleDateString("en-CA", { timeZone: IST_TZ });
  const timeTxt = d.toLocaleTimeString("en-IN", { hour12: false, timeZone: IST_TZ });
  if (day === nowDay) return `${label} ${timeTxt} IST`;
  const dateTxt = d.toLocaleDateString("en-IN", { day: "2-digit", month: "short", timeZone: IST_TZ });
  return `${label} ${dateTxt}, ${timeTxt} IST`;
}
export function updatedTag(v = Date.now(), { label = "Updated", testid, style } = {}) {
  const d = v == null || v === "" ? null : (v instanceof Date ? v : new Date(typeof v === "number" && v < 1e12 ? v * 1000 : v));
  const valid = d && !Number.isNaN(d.getTime());
  return h("time", {
    class: "ws-updated",
    datetime: valid ? d.toISOString() : null,
    title: valid ? `${label}: ${d.toLocaleString("en-IN", { hour12: false, timeZone: IST_TZ })} IST` : `${label} unavailable`,
    style,
    dataset: testid ? { testid } : undefined,
  }, fmtUpdated(v, label));
}
export const tone = (v) => (v > 0 ? "pos" : v < 0 ? "neg" : "");

export const badge = (text, kind = "") => h("span", { class: `ws-badge ${kind}` }, text);

// kind: loading | empty | error | unavailable. Use instead of inventing data.
export const stateMsg = (kind, msg) => h("div", { class: `ws-state ${kind}`, role: kind === "error" ? "alert" : "status" }, msg);

export function panel(title, body, { actions = [], id } = {}) {
  return h("section", { class: "ws-panel", id, "aria-label": title },
    h("header", {}, h("h2", {}, title), ...actions),
    h("div", { class: "ws-body" }, body));
}

// columns: [{key, label, num?, render?(row)}]
export function table(columns, rows, { empty = "No records.", caption } = {}) {
  if (!rows?.length) return stateMsg("empty", empty);
  return h("table", { class: "ws-table" },
    caption ? h("caption", { class: "sr-only" }, caption) : null,
    h("thead", {}, h("tr", {}, columns.map(c => h("th", { class: c.num ? "num" : null, scope: "col" }, c.label)))),
    h("tbody", {}, rows.map(r => h("tr", {}, columns.map(c => h("td", { class: c.num ? "num" : null }, c.render ? c.render(r) : (r[c.key] ?? "—")))))));
}

export function metric(label, value, kind = "") {
  return h("div", { class: "ws-metric" }, h("span", {}, label), h("strong", { class: kind }, value));
}

// "#radar/ipos" -> "ipos" (or fallback)
export function subview(fallback = "") {
  const part = location.hash.replace(/^#/, "").split("?")[0].split("/")[1];
  return part || fallback;
}

export function tabs(base, items, current) {
  return h("nav", { class: "ws-tabs", "aria-label": "Sections" },
    items.map(([id, label]) => h("a", { href: `#${base}/${id}`, "aria-current": id === current ? "page" : null }, label)));
}

// Run fn(root) whenever workspace `id` becomes visible (and once now if it already is).
export function onView(id, fn) {
  const root = document.getElementById(`ws-${id}`);
  const run = () => { if (document.documentElement.dataset.nexusWorkspace === id) Promise.resolve(fn(root)).catch(e => root.replaceChildren(stateMsg("error", e.message))); };
  window.addEventListener("nexus:view", run);
  window.addEventListener("hashchange", () => queueMicrotask(run));
  run();
  return root;
}

// Poll only while workspace `id` is visible (uses NexusStore lifecycle).
export const poll = (key, fn, ms, id) => NexusStore.registerPoller(key, fn, ms, Array.isArray(id) ? id : [id]);

export async function safeRead(path, opts) {
  try { return { data: await read(path, opts) }; } catch (error) { return { error: error.message || String(error) }; }
}

// Reuses the legacy contract: terminal.js selects it; listen for "nexus:instrument" (detail = symbol) to react.
export function selectSymbol(symbol) {
  NexusStore.set("symbol", symbol);
  window.dispatchEvent(new CustomEvent("nexus:instrument-picked", { detail: { target: "terminal", row: { symbol } } }));
}

// ---- Shell lane additions (add-only) ----
// Reuses the shared #toast element owned by terminal.js.
let toastTimer;
export function toast(message) {
  const el = document.getElementById("toast");
  if (!el) return;
  el.textContent = message;
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, 4500);
}

// Five primary workspaces + Settings: single list for nav-adjacent UI (search, cross-links).
export const WORKSPACE_LINKS = [
  ["Home", "#home"], ["Discover", "#discover"], ["AI Research", "#ai-research"],
  ["Portfolio", "#portfolio"], ["Activity", "#activity"], ["Settings", "#settings"],
];
