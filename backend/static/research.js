const $ = (id) => document.getElementById(id);
const display = (value) => value == null ? "—" : String(value);
const integers = new Intl.NumberFormat("en-IN");
const stamp = new Intl.DateTimeFormat("en-IN", { dateStyle: "medium", timeStyle: "short", timeZone: "Asia/Kolkata" });
const fields = { mode: "mode", minutes: "minutes", calls: "ai_calls", shortlist: "shortlist", budget: "ai_paid_usd",
  daily: "ai_daily_usd", monthly: "ai_monthly_usd", profile: "performance_profile" };
let view, selection = new URLSearchParams(location.search).get("research") || "", syncTime = 0, searchQuery = "", searchExchange = "BOTH", searchOffset = 0;
let renderId = 0, renderCtrl = null;

function set(id, value) { $(id).textContent = display(value); }
function item(tag, label) {
  const element = document.createElement(tag);
  element.textContent = display(label);
  return element;
}
function link(label, url) { const result = item("a", label); result.href = url; return result; }
function option(value, label) { const result = item("option", label); result.value = value; return result; }
function button(label, callback) {
  const result = item("button", label);
  result.type = "button";
  result.addEventListener("click", () => Promise.resolve(callback()).catch((error) => set("research-message", error.message)));
  return result;
}
function title(value) { return value?.toLowerCase().replaceAll("_", " ").replace(/^./, (letter) => letter.toUpperCase()) ?? "—"; }
function rupees(value) { return value == null ? "—" : `₹${integers.format(value)}`; }
function usd(value) { return `$${(value / 1_000_000).toFixed(4)}`; }
function pairs(id, list) { $(id).replaceChildren(...list.flatMap(([key, value]) => [item("span", key), item("strong", value)])); }
async function api(path, method = "GET", data, signal) {
  const response = await fetch(`/api/research/${path}`, { method, cache: "no-store", signal,
    ...(data !== undefined ? { headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) } : {}) });
  const body = await response.json();
  if (!response.ok) {
    const errors = Array.isArray(body.detail) ? body.detail.map((error) => error.msg).join(". ") : body.detail;
    throw new Error(errors || "Research request failed.");
  }
  return body;
}
function table(id, headers, rows, empty) {
  const container = $(id);
  if (!rows.length) { const message = item("p", empty); message.className = "empty"; container.replaceChildren(message); return; }
  const table = document.createElement("table");
  const head = table.createTHead().insertRow();
  for (const name of headers) head.append(item("th", name));
  const body = table.createTBody();
  for (const row of rows) {
    const line = body.insertRow();
    for (const value of row) {
      const cell = line.insertCell();
      if (value instanceof Node) cell.append(value);
      else cell.textContent = display(value);
    }
  }
  container.replaceChildren(table);
}

function clock() {
  const run = view?.run;
  if (!run || !["RUNNING", "PAUSED", "QUEUED"].includes(run.state)) { set("research-clock", null); return; }
  const seconds = Math.max(0, Math.ceil(run.expires - (Date.now() / 1000 + syncTime)));
  set("research-clock", [Math.floor(seconds / 3600), Math.floor(seconds % 3600 / 60), seconds % 60]
    .map((part) => String(part).padStart(2, "0")).join(":"));
}

async function findings(symbol) {
  const details = await api(`sessions/${view.run.id}/findings/${encodeURIComponent(symbol)}`);
  const box = $("research-findings");
  const header = item("div", null);
  header.className = "panel-head";
  header.replaceChildren(item("h2", symbol), button("Close", () => { box.hidden = true; }));
  const copy = item("div", null);
  copy.className = "live-decision-copy";
  copy.replaceChildren(item("p", details.summary));
  copy.append(link("Company financials", `/?company=${encodeURIComponent(symbol)}#investment`));
  if (details.reopen_reason) copy.append(item("p", details.reopen_reason));
  for (const value of details.evidence.fundamental?.ratios || []) copy.append(item("p", `${value.name} · ${value.company_value} (Upstox)`));
  if (!details.evidence.fundamental) copy.append(item("p", "Verified fundamentals were unavailable for this review."));
  for (const source of [...(details.evidence.news || []), ...(details.evidence.public_intelligence || [])]) {
    try {
      const url = new URL(source.ref || source.url);
      if (url.protocol !== "https:") continue;
      const reference = link(source.title || url.hostname, url.href);
      reference.rel = "noopener noreferrer";
      reference.target = "_blank";
      copy.append(reference);
    } catch { /* This record lacks a valid source link. */ }
  }
  for (const report of details.reports) {
    copy.append(item("p", `${report.agent} · ${title(report.state)}${report.model && report.model !== "—" ? ` · ${report.model}` : ""}`),
      item("p", report.rationale));
    for (const objection of report.objections || []) copy.append(item("p", objection));
  }
  box.replaceChildren(header, copy);
  box.hidden = false;
  box.scrollIntoView({ block: "nearest" });
}

async function render() {
  const id = ++renderId;
  renderCtrl?.abort();
  const ctrl = new AbortController();
  renderCtrl = ctrl;
  let response;
  try {
    response = await api("sessions" + (selection ? `?id=${encodeURIComponent(selection)}` : ""), "GET", undefined, ctrl.signal);
  } catch (err) {
    if (err?.name === "AbortError" || id !== renderId) return;
    throw err;
  }
  if (id !== renderId || ctrl.signal.aborted) return;
  view = response;
  const { run, counts, current_task: task, agents } = view;
  syncTime = (view.now || Date.now() / 1000) - Date.now() / 1000;
  set("research-state", title(run?.state || "idle"));
  const total = counts.eligible || 0;
  const filtered = (counts.FILTERED || 0) + (counts.UNAVAILABLE || 0);
  set("research-eligible", total ? integers.format(total) : null);
  set("research-scanned", integers.format(counts.scanned || 0));
  set("research-filtered", integers.format(filtered));
  set("research-reviewed", integers.format(counts.ai_complete || 0));
  const open = ["QUEUED", "RUNNING", "PAUSED"];
  $("research-start").disabled = view.active_jobs.length >= view.job_limit;
  document.querySelectorAll("[data-research-action]").forEach((control) => {
    const action = control.dataset.researchAction;
    const resumable = run?.state === "PAUSED" || (run?.state === "INTERRUPTED" && run.expires > view.now);
    control.disabled = action === "pause" ? !["RUNNING", "QUEUED"].includes(run?.state) : action === "resume" ? !resumable : !open.includes(run?.state);
  });
  const summary = Object.entries(run?.calendar || {}).map(([venue, status]) => [venue, `${title(status.phase)} · ${status.reference_date ?? "No completed session"}`]);
  const throughput = view.screen_performance;
  if (throughput) summary.push(
    ["Recent screening throughput", `${throughput.instruments_per_second} instruments/s`],
    ["Batch latency p50 / p95 / p99", `${throughput.p50_batch_ms} / ${throughput.p95_batch_ms} / ${throughput.p99_batch_ms} ms`],
    ["Recent cache / archive / history loads", `${throughput.warm_instruments} / ${throughput.archive_instruments} / ${throughput.historical_fetches}`]);
  const pressure = view.resource_pressure;
  if (pressure?.process_cpu_pct != null) summary.push(["NEXUS CPU / available RAM", `${pressure.process_cpu_pct}% / ${pressure.available_ram_mib ?? "—"} MiB`]);
  if (pressure?.background_reduction?.length) summary.push(["Background workload reduced", pressure.background_reduction.join(" · ")]);
  for (const [reason, count] of Object.entries(view.filters || {})) summary.push([reason, count]);
  pairs("research-progress", [["Task", task ? [task.kind, task.symbol].filter(Boolean).join(" · ") : "None running"],
    ["Pending instruments", counts.QUEUED || 0], ["Returned historical candles", counts.with_candles || 0],
    ["Reused historical calculations", counts.cache_hits || 0], ["Ranked", counts.RANKED || 0],
    ["Jobs running / queued / paused", ["RUNNING", "QUEUED", "PAUSED"].map((status) => view.jobs[status] || 0).join(" / ")],
    ["Provider requests sent", view.usage.reduce((count, provider) => count + provider.dispatched, 0)],
    ["Usable provider responses", view.usage.reduce((count, provider) => count + provider.responses, 0)],
    ["Validated specialist reviews", counts.validated_reviews || 0], ["Completed targeted reviews", counts.ai_targeted || 0],
    ["Partial / failed AI analyses", `${counts.ai_partial || 0} / ${counts.ai_failed || 0}`],
    ["Deterministic only / compliance held", `${counts.deterministic || 0} / ${counts.compliance_held || 0}`],
    ["Main Brain conclusions", counts.main_brain_conclusions || 0], ["Risk-approved entries", counts.risk_approved || 0],
    ...(view.review_status ? [["Specialist status", view.review_status]] : []),
    ["Estimated research spend", usd(view.usage.reduce((spend, provider) => spend + provider.microusd, 0))],
    ...view.usage.map((provider) => [provider.provider, `${provider.dispatched} sent · ${provider.calls} reservations · ${usd(provider.microusd)}`]),
    ...(view.usage.some((provider) => provider.legacy_responses) ? [["Older usage records", "These attempts predate dispatch tracking."]] : []),
    ...summary, ...(run?.error ? [["Most recent data issue", run.error]] : [])]);
  table("research-agents", ["Analyst", "Symbol", "Provider and model"], agents.map((agent) => [agent.role, agent.symbol,
    agent.provider ? `${agent.provider.provider} / ${agent.provider.model}` : "Preparing evidence"]), "No active research agents.");
  table("research-leaders", ["Symbol", "Historical close", "Completed session", "20-session return", "Research score", "Review", "Reopening check", "Evidence"],
    view.leaders.map((row) => [row.symbol, rupees(row.metrics.close), row.metrics.session_date,
      row.metrics.return_pct == null ? null : `${row.metrics.return_pct}%`, row.score, title(row.review_state || "screened"),
      row.reopen_state ? title(row.reopen_state) : "—", row.review_state && row.review_state !== "ANALYSING" ? button("Findings", () => findings(row.symbol)) : "—"]),
    "No ranked historical observations yet.");
  const history = $("research-history");
  history.replaceChildren(option("", "Current / latest"), ...view.history.map((entry) => option(entry.id,
    `${entry.mode === "individual" ? entry.symbol : title(entry.mode)} · ${title(entry.state)} · ${stamp.format(new Date(entry.created * 1000))}`)));
  history.value = selection;
  const save = $("save-research-watchlist");
  save.hidden = !run || !["COMPLETED", "PARTIAL"].includes(run.state);
  if (!save.hidden) save.href = `/?shortlist=${encodeURIComponent(run.id)}#investment`;
  clock();
}

async function search(offset = 0) {
  searchOffset = offset;
  const params = new URLSearchParams({ q: searchQuery, exchange: searchExchange, offset });
  const result = await api(`instruments?${params}`);
  table("research-search-results", ["Symbol", "Company", "Exchange", "ISIN", "Research", "Chart"],
    result.rows.map((row) => [row.symbol, row.name, row.exchange, row.isin, button("Select", async () => {
      $("research-symbols").value = row.symbol;
      $("research-mode").value = "individual";
      $("research-symbols").focus();
      const quote = await api(`instruments/${encodeURIComponent(row.symbol)}/quote`);
      set("research-message", `${row.symbol} · ${rupees(quote.price)} · Last recorded trade ${stamp.format(new Date(quote.observed_at * 1000))} IST`);
    }), link("Historical chart", `/?symbol=${encodeURIComponent(row.symbol)}#chart`)]), "No matching instruments.");
  const controls = item("div", null); controls.className = "panel-toolbar";
  controls.replaceChildren(item("span", `${result.total} results`));
  if (offset) controls.append(button("Previous", () => search(Math.max(0, searchOffset - 30))));
  if (offset + 30 < result.total) controls.append(button("Next", () => search(searchOffset + 30)));
  $("research-search-results").append(controls);
}

$("research-history").addEventListener("change", () => {
  selection = $("research-history").value;
  $("research-findings").hidden = true;
  render().catch((error) => set("research-message", error.message));
});
$("research-search").addEventListener("submit", (event) => {
  event.preventDefault();
  [searchQuery, searchExchange] = [$("research-query").value.trim(), $("research-exchange").value];
  search().catch((error) => set("research-message", error.message));
});
$("research-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  $("research-start").disabled = true;
  const payload = Object.fromEntries(Object.entries(fields).map(([id, name]) => [name,
    ["mode", "profile"].includes(id) ? $("research-" + id).value : $("research-" + id).valueAsNumber]));
  payload.symbols = $("research-symbols").value.split(",").map((value) => value.trim()).filter(Boolean);
  try {
    const result = await api("sessions", "POST", payload);
    selection = result.research_id;
    $("research-findings").hidden = true;
    set("research-message", "Research request recorded. Its status is shown below.");
    await render();
  } catch (error) { set("research-message", error.message); $("research-start").disabled = false; }
});

async function archiveSummary() {
  const venue = $("exchange-archive-form").elements.exchange.value;
  const [rows, ranking] = await Promise.all([api("exchange-archive"), api("exchange-archive/ranking?exchange=" + encodeURIComponent(venue))]);
  table("exchange-archive-table", ["Exchange", "Sessions", "Latest date", "Stored observations"],
    rows.map((row) => [row.exchange, row.sessions, row.latest, integers.format(row.rows)]), "No exchange reports imported.");
  table("exchange-archive-ranking", ["Instrument", "Raw close", "Daily change", "Volume", "Report date"],
    ranking.rows.map((row) => [row.symbol, rupees(row.close), `${row.move}%`, integers.format(row.volume), ranking.date]),
    "Import an exchange report to see its recorded movers.");
}

$("exchange-archive-form").elements.exchange.addEventListener("change", () =>
  archiveSummary().catch((error) => set("exchange-archive-status", error.message)));
$("exchange-archive-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const submit = form.querySelector("button");
  const report = form.elements.report.files[0];
  if (!await window.nexusConfirm("Import exchange report", `Import ${report?.name ?? "this report"} into the ${form.elements.exchange.value} history?`)) return;
  submit.disabled = true;
  try {
    const response = await fetch(`/api/research/exchange-archive?exchange=${encodeURIComponent(form.elements.exchange.value)}`,
      { method: "POST", body: form.elements.report.files[0], cache: "no-store" });
    const result = await response.json();
    if (!response.ok) throw new Error(typeof result.detail === "string" ? result.detail : "Exchange report unavailable.");
    const v = result.validation || {}, f = result.freshness || {};
    const notes = [`${result.date}`, `${integers.format(result.instruments)} listings`, result.duplicate ? "Already imported" : "Imported"];
    if (v.price_breaks) notes.push(`${v.price_breaks} price break(s) detected`);
    if (v.missing_sessions_warning) {
      const nMiss = v.missing_sessions_count ?? v.missing_sessions?.length;
      const src = v.calendar_source ? ` (${v.calendar_source})` : "";
      notes.push(nMiss != null ? `${nMiss} missing trading session(s)${src}` : `gap of ${v.session_gap_days} days since ${v.previous_session}`);
    }
    if (f.provisional_superseded) notes.push(`${f.provisional_superseded} provisional superseded`);
    if (f.eligible_total != null && f.eligible_covered != null) notes.push(`coverage ${integers.format(f.eligible_covered)}/${integers.format(f.eligible_total)}`);
    set("exchange-archive-status", notes.join(" · "));
    await archiveSummary();
  } catch (error) { set("exchange-archive-status", error.message); }
  finally { submit.disabled = false; }
});

function showArchive() {
  if (window.NexusStore.getPage() === "market-research") archiveSummary().catch((error) => set("exchange-archive-status", error.message));
}
window.addEventListener("hashchange", showArchive);
showArchive();
for (const control of document.querySelectorAll("[data-research-action]")) control.addEventListener("click", async () => {
  if (!view?.run) return;
  try {
    await api(`sessions/${view.run.id}/${control.dataset.researchAction}`, "POST");
    set("research-message", "Research session updated.");
    await render();
  } catch (error) { set("research-message", error.message); }
});

function navigate() {
  if (window.NexusStore.getPage() !== "market-research") return;
  const origin = new URLSearchParams(location.search);
  if (origin.has("symbol")) {
    $("research-mode").value = "individual";
    $("research-symbols").value = origin.get("symbol");
  } else if (origin.get("mode") === "long_term") $("research-mode").value = "long_term";

}
window.addEventListener("hashchange", navigate);
window.NexusStore.registerPoller("research", () => render().catch(error => set("research-message", error.message)), 3200, ["market-research"]);
window.NexusStore.registerPoller("research-clock", clock, 1000, ["market-research"]);
navigate();
