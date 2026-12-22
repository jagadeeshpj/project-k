import { displayLabel } from "./instrument-utils.js";

const $ = (id) => document.getElementById(id);
const root = document.documentElement;
const params = new URLSearchParams(location.search);
const format = new Intl.NumberFormat("en-IN", { maximumFractionDigits: 2 });
const dates = new Intl.DateTimeFormat("en-IN", { dateStyle: "medium", timeStyle: "short", timeZone: "Asia/Kolkata" });
const money = (value) => value == null ? "—" : `₹${format.format(value)}`;
const percent = (value) => value == null ? "—" : `${format.format(value)}%`;
const stamp = (value) => value == null ? "—" : `${dates.format(new Date(value * 1000))} IST`;
const words = (value) => value ? value.toLowerCase().replaceAll("_", " ") : "—";
let offset = 0, total = 0, limit = 30, stopBoardPoll = null, debounce, boardRequest, lastSymbol, companyRequest, researchRefresh, activeSector;

function element(tag, value, css) {
  const node = document.createElement(tag);
  if (value != null) node.textContent = value;
  if (css) node.className = css;
  return node;
}

function anchor(label, url) {
  const node = element("a", label);
  node.href = url;
  return node;
}

async function request(url, signal) {
  const response = await fetch(url, { signal, cache: "no-store" });
  const data = await response.json();
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Request unavailable.");
  return data;
}

function emptyNote(view) {
  if (view === "multibaggers") return "Validated multibagger ranking is pending. Use long-term research to review available candidates.";
  if (view === "reviewed") return "No opportunity in this scan has five completed specialist reviews.";
  if (view === "approved") return "No opportunity has a current independent paper-trading approval.";
  if (view === "fundamental") return "No screened opportunity has verified positive revenue growth in the available financial statements.";
  return "No matching observations in the available scan.";
}

function boardTable(rows, view, target = "board-table") {
  const table = document.createElement("table");
  const labels = ["Instrument", "Price / date", "Change", "Relative volume", view === "approved" ? "Composite score" : "Technical", "Review / risk"];
  const heading = table.createTHead().insertRow();
  for (const label of labels) {
    const header = element("th", label);
    header.scope = "col";
    heading.append(header);
  }
  const body = table.createTBody();
  for (const row of rows) {
    const line = body.insertRow();
    const company = line.insertCell();
    const label = element("small", row.name);
    company.append(anchor(displayLabel(row.symbol, row.exchange), `/?symbol=${encodeURIComponent(row.symbol)}#chart`), label);
    if (root.dataset.nexusView === "scanner") label.append(" · ", anchor("Watchlist", `/?watch=${encodeURIComponent(row.symbol)}#investment`));
    const price = line.insertCell();
    price.append(document.createTextNode(money(row.price)), element("small", row.price == null ? words(row.freshness)
      : row.session_date ? `${row.session_date} · historical` : `${stamp(row.observed_at)} · ${words(row.freshness)}`));
    line.insertCell().textContent = percent(row.change);
    line.insertCell().textContent = row.relative_volume == null ? "—" : `${format.format(row.relative_volume)}×`;
    const technical = line.insertCell();
    const score = view === "approved" ? row.composite_score : row.technical;
    technical.textContent = score == null ? "—" : format.format(score);
    if (view !== "approved" && row.technical != null) technical.title = `Preliminary technical rank · observed turnover ${money(row.turnover)}`;
    const review = line.insertCell();
    const outcome = row.outcome ? words(row.outcome).toUpperCase() : null;
    review.textContent = view === "preliminary" ? "Technical only" : row.stage || "Technical only";
    if (outcome) review.append(element("small", outcome));
    if (row.valid_votes) review.append(element("small", `${row.support}/${row.valid_votes} supports · ${words(row.risk_state)}`));
    if (row.catalyst && view === "catalysts") review.append(element("small", row.catalyst));
    else if (row.financial_growth != null && view === "fundamental") review.append(element("small", `Revenue YoY ${percent(row.financial_growth)}`));
    else if (row.reason) review.append(element("small", row.reason));
  }
  const empty = target === "board-approved" ? "No AI-reviewed opportunities yet. Market Scanner shows preliminary technical rankings." : emptyNote(view);
  $(target).replaceChildren(rows.length ? table : element("p", empty, "empty"));
}

async function loadBoard() {
  if (root.dataset.marketMode === "fixture" || !["command", "scanner"].includes(root.dataset.nexusView)) return;
  boardRequest?.abort();
  const controller = new AbortController();
  boardRequest = controller;
  const command = root.dataset.nexusView === "command";
  const view = command ? "preliminary" : $("board-view").value;
  const query = new URLSearchParams({ view, q: $("board-query").value.trim(), exchange: $("board-exchange").value, offset, limit });
  if (!command && activeSector) query.set("sector", activeSector);
  try {
    const [{ rows, total: count, coverage }, approved] = await Promise.all([
      request(`/api/opportunities?${query}`, controller.signal),
      command ? request("/api/opportunities?view=approved&limit=10", controller.signal) : null,
    ]);
    if (controller.signal.aborted) return;
    total = count;
    $("board-title").textContent = command ? "Preliminary technical screen" : "Market opportunities";
    if (approved) boardTable(approved.rows, "approved", "board-approved");
    if (offset && offset >= total) { offset = Math.max(0, Math.floor((total - 1) / limit) * limit); return loadBoard(); }
    const srcLabel = coverage.source === "HISTORICAL" ? "Historical scan" : coverage.source === "SESSION"
      ? "Trading scan" : coverage.source === "DISCOVERY" ? "Full-market discovery" : "No market scan";
    $("board-source").textContent = coverage.scan_status ? `${srcLabel} · ${coverage.scan_status}` : srcLabel;
    const stats = [`${format.format(coverage.attempted)} of ${coverage.eligible == null ? "—" : format.format(coverage.eligible)} attempted`,
      `${format.format(coverage.scanned)} with data`, `${format.format(coverage.ranked)} ranked`,
      `${format.format(coverage.filtered)} filtered`, `${format.format(coverage.unavailable)} unavailable`,
      `${format.format(coverage.subscriptions)} subscribed`, `${format.format(coverage.positions)} open positions`];
    if (coverage.fresh != null) stats.push(`${format.format(coverage.fresh)} fresh · ${format.format(coverage.stale)} stale`);
    if (coverage.catalog) stats.push(`${format.format(coverage.catalog)} catalog instruments`);
    if (coverage.ai_pending) stats.push(`${format.format(coverage.ai_pending)} in AI queue or review`);
    if (coverage.reference) stats.push(coverage.reference);
    $("board-coverage").textContent = stats.join(" · ");
    const messages = [];
    if (coverage.eligible && coverage.attempted < coverage.eligible) messages.push("Partial coverage. Rank reflects the observations processed so far.");
    if (coverage.ai_complete === 0) messages.push("No completed five-specialist review in this scan.");
    else if (coverage.ai_complete) messages.push(`${coverage.ai_complete} completed AI reviews.`);
    if (view === "preliminary") messages.push("Technical rank only · awaiting AI review. Turnover and other observed measures break ties.");
    if (view === "reviewed") messages.push("Completed reviews sort by specialist support, evidence coverage, then technical rank. Paper approval also requires a separate risk check.");
    $("board-message").textContent = messages.join(" ");
    boardTable(rows, view);
    $("board-page").textContent = total ? `${offset + 1}–${offset + rows.length} of ${format.format(total)}` : "0 matches";
    $("board-previous").disabled = offset === 0;
    $("board-next").disabled = offset + limit >= total;
  } catch (error) {
    if (!controller.signal.aborted) $("board-message").textContent = error.message;
  }
}

function list(container, title, rows) {
  container.append(element("h3", title));
  const dl = element("dl");
  for (const [key, value] of rows) dl.append(element("dt", key), element("dd", value));
  container.append(dl);
}

function renderReviews(data) {
  const target = $("company-research-summary");
  target.replaceChildren(element("h3", "Recorded AI research"));
  if (data.active.length) target.append(element("p", "Specialist research is in progress."));
  const records = [...(data.session_review ? [data.session_review] : []), ...data.historical];
  if (!records.length) target.append(element("p", "No completed research is stored for this instrument."));
  for (const record of records) {
    const group = element("details");
    const timestamp = stamp(record.completed || record.at);
    const report = record.summary || `Main Brain ${record.action} · risk ${words(record.state)}`;
    group.append(element("summary", `${record.run_id ? "Historical" : "Trading session"} · ${timestamp}`), element("p", report));
    if (record.reason || record.reopen_reason) group.append(element("p", record.reason || record.reopen_reason));
    if (record.reopen_state) group.append(element("p", `Reopening check · ${words(record.reopen_state)}`));
    for (const note of record.reports) {
      const valid = note.source !== "Unavailable" && note.state !== "INCOMPLETE";
      group.append(element("strong", [note.agent, valid ? (note.verdict || note.state) : "Unavailable", note.model && note.model !== "—" ? note.model : null]
        .filter(Boolean).join(" · ")), element("p", note.rationale));
      if (note.objections?.length) group.append(element("p", `Objections · ${note.objections.join(" · ")}`));
    }
    for (const url of record.links) {
      const link = anchor(new URL(url).hostname, url);
      link.rel = "noopener noreferrer";
      link.target = "_blank";
      group.append(link, document.createTextNode(" "));
    }
    target.append(group);
  }
}

function loadCompany(symbol) {
  if (!symbol || root.dataset.marketMode === "fixture" || root.dataset.nexusView !== "chart" || symbol === lastSymbol) return;
  lastSymbol = symbol;
  companyRequest?.abort();
  clearInterval(researchRefresh);
  const controller = new AbortController();
  companyRequest = controller;
  const escaped = encodeURIComponent(symbol);
  const show = (operation, onSuccess, onError) => operation.then((data) => { if (!controller.signal.aborted) onSuccess(data); })
    .catch((error) => { if (!controller.signal.aborted && onError) onError(error); });
  const read = (url) => request(url, controller.signal);
  const financials = $("company-financial-summary");
  $("company-overview-title").textContent = `${displayLabel(symbol)} · Research and financials`;
  $("company-watchlist-link").href = `/?watch=${encodeURIComponent(symbol)}#investment`;
  $("company-financial-link").href = `/?company=${escaped}#investment`;
  $("company-research-link").href = `/?symbol=${escaped}#market-research`;
  financials.textContent = "Loading company financials…";
  $("company-research-summary").textContent = "Loading stored research…";
  show(read(`/api/research/instruments/${escaped}/quote`), (data) => window.dispatchEvent(new CustomEvent("nexus:recorded-quote", { detail: data })));
  show(read(`/api/investment/financials/${escaped}`), (data) => {
    financials.replaceChildren();
    if (!data.rows.length) { financials.textContent = "Verified financial statements were unavailable."; return; }
    const latest = data.rows[0];
    list(financials, `Annual results · ${latest.period_ending}`, [["Revenue (crore)", money(latest.revenue_cr)],
      ["Revenue YoY", percent(latest.revenue_yoy_pct)], ["Net profit (crore)", money(latest.net_profit_cr)],
      ["Operating margin", percent(latest.operating_margin_pct)], ["Operating cash flow (crore)", money(latest.operating_cash_flow_cr)]]);
  }, (error) => { financials.textContent = error.message; });
  const readResearch = () => show(read(`/api/opportunities/company/${escaped}`), renderReviews,
    (error) => { $("company-research-summary").textContent = error.message; });
  readResearch();
  researchRefresh = setInterval(readResearch, 15000);
}

const firstView = params.get("view");
if ([...$("board-view").options].some((option) => option.value === firstView)) $("board-view").value = firstView;
function resetPage() {
  offset = 0;
  total = 0;
  $("board-previous").disabled = true;
  $("board-next").disabled = true;
}
for (const id of ["board-view", "board-exchange"]) $(id).addEventListener("change", () => { resetPage(); loadBoard(); });
$("board-query").addEventListener("input", () => {
  clearTimeout(debounce);
  resetPage();
  debounce = setTimeout(loadBoard, 260);
});
$("board-previous").addEventListener("click", () => { offset = Math.max(0, offset - limit); loadBoard(); });
$("board-next").addEventListener("click", () => { if (offset + limit < total) { offset += limit; loadBoard(); } });
window.addEventListener("nexus:view", ({ detail }) => {
  root.dataset.marketMode = detail.fixture ? "fixture" : "upstox";
  stopBoardPoll?.();
  stopBoardPoll = null;
  resetPage();
  limit = detail.page === "command" ? 7 : 30;
  if (detail.page === "chart") loadCompany(detail.symbol);
  else {
    lastSymbol = null;
    companyRequest?.abort();
    clearInterval(researchRefresh);
  }
  if (["command", "scanner"].includes(detail.page)) {
    loadBoard();
    if (window.NexusStore?.registerPoller) {
      stopBoardPoll = window.NexusStore.registerPoller("market-board", loadBoard, 8000, ["scanner", "command", "overview"]);
    }
  } else boardRequest?.abort();
});
window.addEventListener("nexus:instrument", ({ detail }) => loadCompany(detail));
window.addEventListener("nexus:sector", ({ detail }) => {
  activeSector = detail;
  resetPage();
  loadBoard();
});
