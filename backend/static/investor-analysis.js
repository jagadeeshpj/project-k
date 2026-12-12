import { displayLabel } from "./instrument-utils.js";

const root = document.getElementById("chart-investor");
const title = document.getElementById("investor-title");
const body = document.getElementById("investor-body");
const status = document.getElementById("investor-status");
const MAX_NEWS = 15;
const NA = "unavailable";
let request;
let current = "";

function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (className) node.className = className;
  return node;
}
const isNum = (value) => typeof value === "number" && Number.isFinite(value);
const num = (value, digits = 1) => (isNum(value) ? value.toLocaleString("en-IN", { maximumFractionDigits: digits }) : NA);
const signed = (value, unit) => (isNum(value) ? `${value > 0 ? "+" : value < 0 ? "−" : ""}${num(Math.abs(value))}${unit}` : NA);
const crore = (value) => (isNum(value) ? `₹${num(value, 0)} cr` : NA);
function day(value) {
  const date = value ? new Date(value) : null;
  return date && !Number.isNaN(date.getTime()) ? date.toLocaleDateString("en-IN", { day: "numeric", month: "short", year: "numeric", timeZone: "Asia/Kolkata" }) : NA;
}
function safeLink(url, label) {
  try {
    const parsed = new URL(url);
    if (parsed.protocol !== "https:") throw new Error("scheme");
    const link = el("a", label);
    link.href = parsed.href;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.append(el("span", " (opens in new tab)", "sr-only"));
    return link;
  } catch { return el("span", label); }
}
function row(label, ...parts) {
  const line = el("div", null, "investor-row");
  line.append(el("strong", label));
  const body = el("span");
  body.append(...parts);
  line.append(body);
  return line;
}

function earnings(data) {
  const note = `publication date ${data?.publication_note || "not supplied by source"}`;
  if (!data || data.data_state === "MISSING" || !data.latest) return row("Earnings", NA, el("br"), note);
  const { latest, yoy = {}, ttm } = data;
  const text = `${day(latest.period_ending)} vs ${day(data.year_ago?.period_ending)} · Revenue ${signed(yoy.revenue_pct, "%")} YoY · Net profit ${signed(yoy.net_profit_pct, "%")} YoY · Op margin ${isNum(latest.operating_margin_pct) ? num(latest.operating_margin_pct) + "%" : NA} (${signed(yoy.operating_margin_pp, " pp")})`;
  const detail = `Period ending ${day(latest.period_ending)} · latest revenue ${crore(latest.revenue_cr)} · TTM revenue ${crore(ttm?.revenue_cr)}${data.data_state === "STALE" ? " · stale" : ""} · ${note}`;
  const out = row("Earnings", text, el("br"), detail);
  for (const flag of data.flags || []) out.lastChild.append(el("br"), `Flag: ${flag}`);
  return out;
}

function ownership(data) {
  if (!data || !data.available) return row("Ownership", NA);
  const names = { promoters: "Promoters", fii: "FII", dii: "DII", mutual_funds: "MF" };
  const parts = Object.entries(names).map(([key, name]) => {
    const item = data.series?.[key];
    const last = item?.values?.at(-1);
    if (!item || !isNum(last)) return `${name} ${NA}`;
    const trend = !item.comparable ? "not comparable" : item.trend === "up" ? (isNum(item.delta_pp) ? `▲${num(Math.abs(item.delta_pp))}` : NA) : item.trend === "down" ? (isNum(item.delta_pp) ? `▼${num(Math.abs(item.delta_pp))}` : NA) : item.trend === "flat" ? "flat" : NA;
    return `${name} ${num(last)}% (${trend})`;
  });
  const pledge = data.pledge?.value;
  parts.push(`pledge: ${isNum(pledge) ? num(pledge) + "%" : data.pledge?.note || "not reported"}`);
  return row("Ownership", parts.join(" · "));
}

function news(items) {
  const list = [...(items || [])].sort((a, b) => Number(b.important) - Number(a.important)).slice(0, MAX_NEWS);
  if (!list.length) return row("Filings & news", NA);
  const out = el("div", null, "investor-row");
  out.append(el("strong", "Filings & news"));
  const ul = el("ul", null, "investor-list");
  for (const item of list) {
    const li = el("li");
    if (item.important) li.append(el("span", "important", "chip"), " ");
    for (const tag of item.tags || []) li.append(el("span", tag, "chip"), " ");
    li.append(safeLink(item.url ?? item.ref, item.title || NA), ` · ${day(item.published_at)} · ${item.kind === "filing" ? "filing" : "headline"}${item.publisher ? " · " + item.publisher : ""}`);
    ul.append(li);
  }
  out.append(ul);
  return out;
}

function flags(items) {
  if (!items?.length) return row("Red flags", "none");
  const out = el("div", null, "investor-row");
  out.append(el("strong", "Red flags"));
  const body = el("ul", null, "investor-list");
  for (const flag of items) {
    const li = el("li", null, flag.severity === "CRITICAL" ? "down" : "amber");
    li.textContent = `⚑ ${flag.severity ?? NA} · ${flag.confirmed ? "confirmed" : "unconfirmed"} · ${flag.code ?? NA} — ${flag.message || ""}`;
    body.append(li);
  }
  out.append(body);
  return out;
}

function gate(data) {
  const line = el("p", null, "investor-gate");
  if (!data) { line.textContent = `Gate: ${NA}`; return line; }
  const verdict = el("strong", `Gate ${String(data.verdict ?? NA).replaceAll("_", " ")}`, data.verdict === "PASS" ? "up" : data.verdict === "HOLD" ? "down" : "amber");
  line.append(verdict, ` · threshold ${isNum(data.threshold_days) ? data.threshold_days + " days" : NA} · data as of ${day(data.reporting_period_end)} · publication date not supplied by source`);
  for (const reason of [...(data.reasons || []), ...(data.warnings || [])]) line.append(el("br"), reason);
  return line;
}

function render(report) {
  const e = report.investor_analysis?.earnings;
  const asOf = e && e.reporting_period_end ? ` · data as of ${day(e.reporting_period_end)}${isNum(e.age_days) ? ` (${e.age_days} days)` : ""}` : "";
  const label = displayLabel(report.symbol || current);
  title.textContent = `Investor analysis · ${label}${asOf}`;
  const content = [];
  if (report.blocked) content.push(el("p", "This issuer is on a compliance hold. Analysis is not shown.", "empty"));
  else if (!report.investor_analysis) content.push(el("p", `Investor analysis ${NA}`, "empty"), gate(report.gate));
  else {
    const a = report.investor_analysis;
    content.push(earnings(a.earnings), ownership(a.ownership), news(a.news), flags(a.red_flags), gate(report.gate));
  }
  body.replaceChildren(...content);
  body.removeAttribute("aria-busy");
  status.textContent = report.blocked || !report.investor_analysis ? "Investor analysis unavailable" : `Investor analysis loaded for ${label}`;
}

function message(text, retry) {
  title.textContent = "Investor analysis";
  const nodes = [el("p", text, "empty")];
  if (retry) {
    const button = el("button", "Retry");
    button.type = "button";
    button.addEventListener("click", () => load(current));
    nodes.push(button);
  }
  body.replaceChildren(...nodes);
  const loading = text.startsWith("Loading");
  if (loading) body.setAttribute("aria-busy", "true"); else body.removeAttribute("aria-busy");
  status.textContent = text;
}

async function load(symbol) {
  request?.abort();
  current = symbol || "";
  if (!current) return message("Investor analysis unavailable");
  const controller = new AbortController();
  request = controller;
  message("Loading investor analysis…");
  try {
    const response = await fetch("/api/investor-analysis/" + encodeURIComponent(current), { signal: controller.signal, cache: "no-store" });
    if (!response.ok) throw new Error(String(response.status));
    const report = await response.json();
    if (!controller.signal.aborted) render(report);
  } catch {
    if (!controller.signal.aborted) message("Investor analysis unavailable", true);
  }
}

window.addEventListener("nexus:view", ({ detail }) => {
  if (detail.page === "chart") { if (detail.symbol !== current) load(detail.symbol); }
  else { request?.abort(); current = ""; }
});
window.addEventListener("nexus:instrument", ({ detail }) => {
  if (detail && detail !== current && document.documentElement.dataset.nexusView === "chart") load(detail);
});
document.getElementById("investor-refresh").addEventListener("click", () => load(current));
