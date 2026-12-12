const $ = (id) => document.getElementById(id);
const messages = $("buddy-messages");
const status = $("buddy-status");
const money = new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR" });
const date = new Intl.DateTimeFormat("en-IN", { dateStyle: "medium", timeStyle: "short", timeZone: "Asia/Kolkata" });
const finished = new Set(["COMPLETE", "PARTIAL", "CLARIFY", "STOPPED", "INTERRUPTED", "FAILED"]);
let chat, watcher, pending, selection = [], revision = 0, sending = false;
let charts = [];

function el(tag, label, style) {
  const element = document.createElement(tag);
  if (label != null) element.textContent = label;
  if (style) element.className = style;
  return element;
}

function link(label, path) {
  const element = el("a", label);
  element.href = path;
  return element;
}

function button(label, run) {
  const item = el("button", label);
  item.type = "button";
  item.addEventListener("click", () => Promise.resolve().then(run).catch((error) => { status.textContent = error.message; }));
  return item;
}

async function api(path, method = "GET", body) {
  const response = await fetch("/api/buddy" + path, { method, cache: "no-store", ...(body ? {
    headers: { "Content-Type": "application/json" }, body: JSON.stringify(body)
  } : {}) });
  const data = await response.json();
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "The research request was rejected.");
  return data;
}

function section(title, nodes, expanded = false) {
  const details = el("details", null, "buddy-evidence");
  details.open = expanded;
  details.append(el("summary", title), ...nodes);
  return details;
}

const metric = (key) => key.replaceAll("_", " ").replace(/^./, (value) => value.toUpperCase());
const price = (value) => value == null ? "Unavailable" : money.format(Number(value));
const stamp = (value) => value ? `${date.format(new Date(value * 1000))} IST` : "Timestamp unavailable";
const number = new Intl.NumberFormat("en-IN", { maximumFractionDigits: 2 });

function technicalFact(key, value) {
  const facts = {
    return_pct: ["20-session change", `${number.format(value)}%`],
    daily_change_pct: ["Latest completed session", `${number.format(value)}%`],
    rsi_14: ["RSI (14)", number.format(value)],
    sma_20: ["20-session moving average", price(value)],
    relative_volume: ["Relative volume", `${number.format(value)}×`],
    bar_volatility_pct: ["Volatility", `${number.format(value)}%`],
    median_daily_turnover: ["Median daily turnover", price(value)],
    return_126_sessions_pct: ["126-session change", `${number.format(value)}%`]
  };
  return (facts[key] ?? [metric(key), number.format(value)]).join(" · ");
}

function cardView(card) {
  const cardNode = el("section", null, "buddy-card");
  const title = el("div", null, "panel-head");
  title.append(el("h3", card.name), el("span", card.verdict, "chip"));
  const observed = card.mark.price == null ? "Market price unavailable" :
    `${price(card.mark.price)} · ${card.mark.source} · ${card.mark.date || stamp(card.mark.at)}`;
  cardNode.append(title, el("p", `${card.symbol} · ${observed}`),
    el("p", card.confidence));
  const facts = Object.entries(card.technical).map(([key, value]) => el("p", technicalFact(key, value)));
  const ratios = card.fundamentals.map((item) => el("p", `${item.name} · ${item.company_value}`));
  const horizon = card.horizons.map((item) => el("p", `${item.horizon} · ${item.assessment}`));
  const events = card.events.map((event) => {
    const item = el("div");
    const source = event.url || event.ref;
    if (source && /^https:\/\//i.test(source)) {
      const ref = link(event.title || "Source", source);
      ref.target = "_blank"; ref.rel = "noopener noreferrer"; item.append(ref);
    } else item.append(el("strong", event.title));
    item.append(el("p", `Published ${stamp(event.published_at)}${event.retrieved_at ? " · Retrieved " + stamp(event.retrieved_at) : ""}${event.conflict ? " · Evidence disagreement" : ""}`));
    return item;
  });
  const reviewed = card.reports.filter((report) => report.state !== "INCOMPLETE");
  const views = reviewed.map((report) => el("p", `${report.agent} · ${report.state} · ${report.rationale}`));
  const incomplete = card.reports.filter((report) => report.state === "INCOMPLETE");
  const sources = card.sources.map((source) => {
    const item = el("p");
    item.append(link(source.name, source.url), ` · ${source.date || stamp(source.at)}`);
    return item;
  });
  const risks = [...card.risks.map((risk) => el("p", risk)), el("p", "Review trigger · A new price observation, verified filing, or material change in evidence.")];
  cardNode.append(section("Technical evidence", facts.length ? facts : [el("p", "Technical history unavailable.")]),
    section("Financial statements and valuation", ratios.length ? ratios : [el("p", "Verified valuation ratios were unavailable.")]),
    section("Public corporate intelligence", events.length ? events : [el("p", "No eligible corporate evidence in the current snapshot.")]),
    section("Bull, bear and risk", [el("p", card.bull || "Bull evidence insufficient."), el("p", card.bear || "Bear evidence insufficient."), ...risks]),
    section("Investment horizons", horizon),
    section("Specialist views", views.length ? views : [el("p", "No validated specialist output was available.")]),
    section("Source references", sources.length ? sources : [el("p", "No dated source references available.")]));
  if (incomplete.length) cardNode.append(section("Specialist diagnostics", incomplete.map((report) =>
    el("p", `${report.agent} · ${report.rationale}`))));
  if (card.financials) {
    const periods = card.financials.annual ? [card.financials.annual, card.financials.quarterly] : [card.financials];
    const periodsList = periods.flatMap((report) => (report?.rows || []).slice(0, 6).map((row) => {
      const values = Object.entries(row).filter(([, value]) => value != null).slice(0, 8);
      return el("p", values.map(([field, value]) => `${metric(field)} ${value}`).join(" · "));
    }));
    if (periodsList.length) cardNode.append(section("Reported financial periods", periodsList));
  }
  if (card.candles?.length > 1 && window.LightweightCharts) {
    const surface = el("div", null, "buddy-chart");
    const chartSection = section("Completed-session chart", [surface]);
    chartSection.addEventListener("toggle", () => {
      if (!chartSection.open || surface.childNodes.length) return;
      const chart = LightweightCharts.createChart(surface, { height: 210, autoSize: true, layout: {
        background: { type: "solid", color: getComputedStyle(cardNode).backgroundColor }, textColor: "#91a9bf" } });
      const series = chart.addSeries(LightweightCharts.LineSeries, { color: "#69b4ff" });
      series.setData(card.candles.map((bar) => ({ time: bar.time, value: bar.close })));
      chart.timeScale().fitContent();
      charts.push(chart);
    });
    cardNode.append(chartSection);
  }
  const controls = el("div", null, "cluster buddy-card-links");
  controls.append(link("Trading Terminal", `/?symbol=${encodeURIComponent(card.symbol)}#chart`),
    link("Save to watchlist", `/?watch=${encodeURIComponent(card.symbol)}#investment`),
    link("Open paper review", `/?symbol=${encodeURIComponent(card.symbol)}#portfolio`));
  if (!card.blocked) {
    const alertForm = el("form", null, "cluster");
    const kind = el("select");
    kind.setAttribute("aria-label", "Research alert type");
    for (const [value, label] of [["above", "Price at or above"], ["below", "Price at or below"],
      ["announcement", "Corporate announcement"], ["earnings", "Earnings result"]]) {
      const option = el("option", label);
      option.value = value;
      kind.append(option);
    }
    const threshold = el("input");
    threshold.type = "number";
    threshold.min = "0.01";
    threshold.step = "0.01";
    threshold.placeholder = "Price (₹)";
    threshold.setAttribute("aria-label", "Alert threshold in rupees");
    threshold.required = true;
    kind.addEventListener("change", () => { threshold.hidden = !(threshold.required = ["above", "below"].includes(kind.value)); });
    const add = el("button", "Create alert");
    alertForm.append(kind, threshold, add);
    alertForm.addEventListener("submit", (event) => {
      event.preventDefault();
      run(async () => {
        await api("/alerts", "POST", { symbol: card.symbol, kind: kind.value, threshold: threshold.required ? Number(threshold.value) : null });
        status.textContent = `Monitoring ${card.symbol} while NEXUS is running.`;
        await alerts();
      })();
    });
    cardNode.append(alertForm);
  }
  cardNode.append(controls);
  return cardNode;
}

function formatReport(turn) {
  const result = turn.result;
  const report = el("div", null, "buddy-report");
  report.append(el("strong", result.summary));
  if (result.market) report.append(el("p", `${result.market.label} · ${stamp(result.market.checked_at)} · ${metric(result.depth)}`));
  for (const note of result.notes || []) report.append(el("p", note));
  if (result.options?.length) {
    const choices = el("div", null, "buddy-choices");
    for (const option of result.options) choices.append(button(`${option.name} · ${option.symbol}`, () => send(turn.question,
      [...(result.resolved || []), option.symbol], turn.mode)));
    report.append(choices);
  }
  if (result.position) {
    const p = result.position;
    const mark = result.cards?.find((card) => card.symbol === p.symbol)?.mark;
    report.append(section("Your stated holding", [
      el("p", `${number.format(p.quantity)} shares · average purchase price ${price(p.average)}`),
      el("p", `Cost basis ${price(p.invested)} · reference value ${price(p.value)}`),
      el("p", p.pnl == null ? "Unrealized return requires a purchase price and a verified market reference." :
        `Unrealized P&L before charges ${price(p.pnl)} (${number.format(p.return_pct)}%)`),
      ...(mark && mark.price != null ? [el("p", `${mark.source} · ${price(mark.price)} · ${mark.date || stamp(mark.at)}`)] : [])
    ], true));
  }
  if (result.scenario) for (const item of result.scenario) report.append(el("p",
    `${price(item.capital)} · ${item.years} years · ${item.annual_rate}% per year → ${price(item.value)}`));
  for (const card of result.cards || []) report.append(cardView(card));
  if (result.coverage) report.append(el("p",
    `${result.coverage.scanned} observed of ${result.coverage.eligible ?? "unavailable"} eligible · ${result.coverage.reference ?? "No reference date"}`));
  for (const row of result.shortlist || []) report.append(el("p",
    `${row.symbol} · ${price(row.price)} · rank ${row.technical ?? "—"} · ${row.freshness}`));
  if (result.portfolio) {
    report.append(el("p", `Paper cash ${price(result.portfolio.cash)} · marked equity ${price(result.portfolio.equity)} · net realized ${price(result.portfolio.realized_net_paise / 100)}`));
    report.append(el("p", `Available cash ${price(result.portfolio.available_cash_paise == null ? null : result.portfolio.available_cash_paise / 100)} · unrealized before costs ${price(result.portfolio.unrealized_before_costs)}`));
    for (const row of result.portfolio.positions) report.append(el("p",
      `${row.symbol} · ${row.quantity} shares · ${row.sector || "Unclassified"} · mark ${price(row.mark)} · ${row.allocation == null ? "Weight unavailable" : `${row.allocation}% of equity positions`}${row.at ? " · " + stamp(row.at) : ""}`));
    const weights = Object.entries(result.portfolio.sector_weights || {}).map(([sector, allocation]) => el("p", `${sector} · ${allocation}% of equity positions`));
    if (weights.length) report.append(section("Sector exposure", weights));
  }
  if (result.stress) {
    const s = result.stress;
    const stressed = s.stressed_equity == null ? null : s.stressed_equity / 100;
    report.append(section("Hypothetical portfolio stress", [el("p", `${s.scenario_description} · stressed equity ${price(stressed)}`),
      el("p", s.assumptions), ...s.data_warnings.map((warning) => el("p", warning))], true));
  }
  for (const row of result.holdings || []) report.append(el("p", `${row.symbol} · ${row.quantity} shares`));
  if (result.holdings_at) report.append(el("p", `${result.holding_source} · ${stamp(result.holdings_at)}`));
  if (result.workspace) {
    const symbol = result.symbols?.[0];
    const target = symbol && result.workspace === "#market-research" ?
      `/?symbol=${encodeURIComponent(symbol)}#market-research` : result.workspace;
    report.append(link("Open evidence workspace", target));
  }
  return report;
}

async function list() {
  const rows = await api("/chats?q=" + encodeURIComponent($("buddy-search").value));
  $("buddy-chats").replaceChildren(...rows.map((row) => {
    const item = button(row.title, () => openChat(row.id));
    item.setAttribute("aria-pressed", String(chat?.id === row.id));
    return item;
  }));
}

async function alerts() {
  const rows = await api("/alerts");
  const visible = rows.filter((row) => !row.cancelled);
  $("buddy-alerts").replaceChildren(...(visible.length ? visible.map((row) => {
    const alert = el("div");
    alert.append(el("p", [row.symbol, metric(row.kind), row.threshold ? price(row.threshold) : null,
      row.triggered ? stamp(row.triggered) : "Waiting"].filter(Boolean).join(" · ")));
    if (!row.triggered) alert.append(button("Cancel alert", async () => { await api("/alerts/" + row.id, "DELETE"); await alerts(); }));
    return alert;
  }) : [el("p", "No research alerts.", "empty")]));
}

function exportReport(turn) {
  const url = URL.createObjectURL(new Blob([JSON.stringify(turn, null, 2)], { type: "application/json" }));
  const anchor = link("", url); anchor.download = "nexus-research-report.json"; anchor.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function render(log) {
  charts.forEach((chart) => chart.remove()); charts = [];
  messages.replaceChildren();
  for (const turn of log) {
    const article = el("article", null, "buddy-turn");
    article.append(el("p", turn.question, "buddy-question"));
    if (turn.result) {
      const content = formatReport(turn);
      article.append(content);
      const actions = el("div", null, "cluster");
      actions.append(button("Copy report", () => navigator.clipboard.writeText(content.innerText)), button("Export report", () => exportReport(turn)),
        button("Regenerate", () => send(turn.question, turn.result.symbols || [], turn.mode)));
      article.append(actions);
    } else article.append(el("p", turn.status.toLowerCase(), "muted"));
    messages.append(article);
  }
  if (!log.length) messages.append(el("p", "Ask a research question or start with one of the examples below.", "empty"));
  const latest = messages.lastElementChild;
  if (latest) messages.scrollTop += latest.getBoundingClientRect().top - messages.getBoundingClientRect().top - 12;
}

async function openChat(id) {
  const token = ++revision;
  const next = await api("/chats/" + id);
  if (token !== revision) return;
  watcher?.close();
  chat = next;
  $("buddy-title").textContent = chat.title;
  $("buddy-rename").disabled = $("buddy-delete").disabled = false;
  render(chat.turns);
  await list();
  if (token !== revision) return;
  const active = chat.turns.findLast((turn) => !finished.has(turn.status));
  if (active) follow(active);
  else { pending = null; $("buddy-stop").disabled = true; $("buddy-send").disabled = sending; }
}

async function newChat() {
  const created = await api("/chats", "POST", { title: "New research" });
  await openChat(created.id);
}

function follow(turn) {
  pending = turn;
  $("buddy-stop").disabled = false;
  $("buddy-send").disabled = true;
  const progress = el("div", null, "buddy-progress");
  messages.append(progress);
  const stream = new EventSource(`/api/buddy/turns/${encodeURIComponent(turn.id)}/events`);
  watcher = stream;
  stream.onmessage = ({ data }) => {
    if (watcher !== stream) return;
    const update = JSON.parse(data);
    status.textContent = update.detail;
    if (update.stage === "finding" && update.payload) progress.append(cardView(update.payload));
    if (update.stage === "research" && update.payload) {
      const jobs = update.payload.runs.map((run) => run.state).join(", ");
      const agents = update.payload.agents.map((agent) => agent.task.split(":").at(-1)).join(", ");
      status.textContent = [update.detail, jobs, agents].filter(Boolean).join(" · ");
    }
  };
  stream.addEventListener("result", async ({ data }) => {
    if (watcher !== stream) return;
    const updated = JSON.parse(data);
    stream.close();
    status.textContent = updated?.status || "Research unavailable.";
    if (chat) await openChat(chat.id);
  });
  stream.onerror = () => { if (watcher === stream) status.textContent = "Waiting to reconnect to the local research stream."; };
}

async function send(question, symbols = selection, mode = $("buddy-mode").value) {
  if (!question?.trim() || sending || pending) return;
  sending = true;
  $("buddy-send").disabled = true;
  status.textContent = "Submitting research…";
  try {
    if (!chat) await newChat();
    await api(`/chats/${chat.id}/turns`, "POST", { id: crypto.randomUUID(), question, mode, symbols });
    selection = [];
    $("buddy-symbols").textContent = "";
    $("buddy-question").value = "";
    await openChat(chat.id);
  } finally {
    sending = false;
    $("buddy-send").disabled = Boolean(pending);
  }
}

function run(action) { return () => Promise.resolve().then(action).catch((error) => { status.textContent = error.message; }); }
$("buddy-new").addEventListener("click", run(newChat));
$("buddy-search").addEventListener("input", run(list));
$("buddy-stop").addEventListener("click", run(async () => { if (pending) await api(`/turns/${pending.id}/stop`, "POST"); }));
$("buddy-rename").addEventListener("click", run(async () => {
  const title = window.prompt("Conversation title", chat.title);
  if (title?.trim()) { await api("/chats/" + chat.id, "PUT", { title }); await openChat(chat.id); }
}));
$("buddy-delete").addEventListener("click", run(async () => {
  if (!await window.nexusConfirm("Delete conversation", "Delete this conversation and its saved reports?")) return;
  await api("/chats/" + chat.id, "DELETE");
  watcher?.close(); chat = null; pending = null; render([]); $("buddy-title").textContent = "NEXUS AI Buddy";
  $("buddy-rename").disabled = $("buddy-delete").disabled = $("buddy-stop").disabled = true;
  $("buddy-send").disabled = false;
  await list();
}));
$("buddy-form").addEventListener("submit", (event) => { event.preventDefault(); run(() => send($("buddy-question").value))(); });
document.querySelectorAll("[data-buddy-question]").forEach((item) => item.addEventListener("click", () => {
  $("buddy-question").value = item.dataset.buddyQuestion.replace("−", "-");
  $("buddy-question").focus();
}));
window.addEventListener("nexus:instrument-picked", ({ detail: { target, row } }) => {
  if (target !== "buddy") return;
  selection = [...new Set([...selection, row.symbol])].slice(-4);
  $("buddy-symbols").textContent = selection.join(", ");
});
function enter() {
  if (window.NexusStore.getPage() === "buddy") run(() => Promise.all([list(), alerts()]))();
}
window.addEventListener("hashchange", enter);
enter();
