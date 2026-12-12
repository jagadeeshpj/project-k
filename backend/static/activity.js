import { displayLabel } from "./instrument-utils.js";
import { NexusStore, read } from "./nexus-store.js";

const $ = (id) => document.getElementById(id);
const write = (id, value) => { $(id).textContent = value ?? "—"; };
const labels = { market: "Market scanning", filters: "Filtering", agents: "AI analysts", opportunities: "Opportunities",
  rejections: "Rejections", providers: "Model switching and quotas", trades: "Paper trades", positions: "Position monitoring",
  pnl: "Profit and loss", risk: "Risk warnings", system: "System alerts", sessions: "Session updates", research: "Independent research" };
const currency = new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR" });
const dates = new Intl.DateTimeFormat("en-IN", { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit", timeZone: "Asia/Kolkata" });
const money = (value) => value == null ? "—" : currency.format(value / 100);
const date = (time) => time ? dates.format(new Date(time)) : "—";
const usd = (value) => value == null ? "—" : "$" + (value / 1000000).toFixed(4);
const title = (value) => value ? value.toLowerCase().replaceAll("_", " ").replace(/^./, (letter) => letter.toUpperCase()) : "Unavailable";
let state, socket, cursor = 0, unread = 0, attentionUnread = 0, reconnectId, streamGeneration = 0;
let retiredStream = Promise.resolve();
let clockDelta = 0, reportId = "";
const events = new Map();
const isOpen = () => ["live", "monitor"].includes(NexusStore.getPage());
const isCompact = () => NexusStore.getPage() === "monitor";
const drawer = $("live-decision");
let opener;

function node(tag, text, style) {
  const result = document.createElement(tag);
  if (text != null) result.textContent = text;
  if (style) result.className = style;
  return result;
}
function option(value, text) { const item = node("option", text); item.value = value; return item; }
function button(text, onClick) {
  const btn = node("button", text);
  btn.addEventListener("click", () => Promise.resolve(onClick()).catch((error) => write("live-message", error.message)));
  return btn;
}
async function api(route, method = "GET", body) {
  const options = { method, cache: "no-store" };
  if (body !== undefined) {
    options.headers = { "Content-Type": "application/json" };
    options.body = JSON.stringify(body);
  }
  const response = await fetch("/api/" + route, options);
  const result = await response.json();
  if (!response.ok) throw new Error(typeof result.detail === "string" ? result.detail : "The workstation request failed.");
  return result;
}
function pairs(id, items) {
  $(id).replaceChildren(...items.flatMap(([key, value]) => [node("span", key), node("strong", value ?? "—")]));
}
function table(id, headings, rows, empty) {
  if (!rows.length) { $(id).replaceChildren(node("p", empty, "empty")); return; }
  const result = node("table");
  const header = result.createTHead().insertRow();
  for (const name of headings) { const item = node("th", name); item.scope = "col"; header.append(item); }
  const body = result.createTBody();
  for (const row of rows) {
    const line = body.insertRow();
    for (const value of row) {
      const cell = line.insertCell();
      if (value instanceof Node) cell.append(value);
      else cell.textContent = value ?? "—";
    }
  }
  $(id).replaceChildren(result);
}

function merge(data, advance = true) {
  const changed = data.events.length || data.unread !== unread || (data.attention_unread ?? data.unread) !== attentionUnread;
  for (const event of data.events) {
    events.set(event.id, event);
    if (advance) cursor = Math.max(cursor, event.id);
  }
  if (events.size > 240) {
    const keys = [...events.keys()].sort((a, b) => advance ? a - b : b - a);
    for (const id of keys.slice(0, events.size - 240)) events.delete(id);
  }
  unread = data.unread;
  attentionUnread = data.attention_unread ?? unread;
  if (changed) showFeed();
}
function showFeed() {
  const minimum = Number($("live-severity").value);
  const category = $("live-category").value;
  const muted = state?.notifications?.muted || [];
  let ordered = [...events.values()].filter((event) => event.severity >= minimum && (category ? category === event.category : !muted.includes(event.category)));
  ordered.sort((a, b) => b.id - a.id);
  if (isCompact()) ordered = ordered.filter((event) => event.severity >= 1)
    .sort((a, b) => Number(b.severity === 3 && !b.read_at) - Number(a.severity === 3 && !a.read_at) || b.id - a.id).slice(0, 3);
  const grouped = new Map();
  for (const event of ordered) {
    const frequent = ["MARKET_SCAN", "FILTER_APPLIED"].includes(event.type);
    const interval = state?.notifications?.frequency_seconds || 60;
    const key = frequent ? `${event.type}:${event.session_id}:${Math.floor(event.created / (interval * 1000))}` : event.id;
    const item = grouped.get(key);
    if (item) item.ids.push(event.id);
    else grouped.set(key, { event, ids: [event.id] });
  }
  const feed = [...grouped.values()].map(({ event, ids }) => {
    const row = node("article", null, `live-event severity-${event.severity}${event.read_at ? "" : " unread"}`);
    const meta = node("div", null, "live-event-meta");
    meta.append(node("strong", event.severity === 3 ? "Critical" : labels[event.category] || title(event.type)), node("time", date(event.created)));
    if (ids.length > 1) meta.append(node("span", `${ids.length} updates`));
    if (event.metadata.symbol && event.metadata.symbol !== "—") meta.append(node("span", displayLabel(event.metadata.symbol)));
    if (!event.read_at && !isCompact()) meta.append(button("Mark read", () => mark(ids)));
    row.append(meta, node("p", event.message));
    if (!isCompact() && event.metadata && Object.keys(event.metadata).length) {
      const details = node("details", null, "audit-details");
      details.append(node("summary", "Event details"), node("pre", JSON.stringify(event.metadata, null, 2)));
      row.append(details);
    }
    if (event.metadata.decision_id && !isCompact()) row.append(button("Open decision", () => decision(event.metadata.decision_id)));
    if (event.type === "PAPER_ORDER_FILLED" && !isCompact()) row.append(button("Open paper fill", () => decision(event.metadata.order_id, "fill")));
    return row;
  });
  const list = $("live-feed");
  const scroll = list.scrollTop;
  list.replaceChildren(...(feed.length ? feed : [node("p", "No matching events recorded.", "empty")]));
  list.scrollTop = scroll;
  const pending = minimum ? attentionUnread : unread;
  write("live-unread", `${pending} ${minimum && pending ? "important " : ""}unread`);
}
async function mark(ids = []) {
  await api("workstation/read", "POST", { ids, through: cursor });
  for (const value of events.values()) if (!ids.length || ids.includes(value.id)) value.read_at = Date.now() / 1000;
  merge(await api(`workstation/events?after=${cursor}`));
}

function renderClock() {
  const end = state?.session?.ends;
  if (!end) { write("live-time", "—"); return; }
  const seconds = Math.max(0, Math.ceil(end - (Date.now() / 1000 + clockDelta)));
  const parts = [Math.floor(seconds / 3600), Math.floor(seconds % 3600 / 60), seconds % 60];
  write("live-time", parts.map((part) => String(part).padStart(2, "0")).join(":"));
}

function renderReport(report) {
  if (!report) { pairs("live-report", [["Summary", "No session report available"]]); return; }
  pairs("live-report", [["State", title(report.state)], ["Attempted / eligible", `${report.scan.attempted} / ${report.scan.eligible ?? "—"}`],
    ["Active / no recent trade / feed stale / unavailable", `${report.scan.fresh ?? "—"} / ${report.scan.illiquid ?? "—"} / ${report.scan.feed_stale ?? report.scan.stale ?? "—"} / ${report.scan.missing ?? "—"}`],
    ["Filtered", Object.values(report.scan.filters).reduce((sum, value) => sum + value, 0)], ["Discovered", report.discovered],
    ["AI-reviewed candidates", report.ai_reviewed], ["Paper buys / sells", `${report.buys} / ${report.sells}`],
    ["Positions fully closed", report.closed_positions],
    ["Realized net P&L", money(report.realized_paise)], ["Paper charges", money(report.fees_paise)],
    ["Sampled drawdown", money(report.drawdown_paise)], ["Equity samples", report.drawdown_samples], ["Configured strategy", report.strategy],
    ["AI dispatches / provider responses / valid reviews", `${report.ai_dispatched ?? "—"} / ${report.ai_responses ?? "—"} / ${report.ai_validated ?? "—"}`],
    ["AI allowance used / estimated cost", `${report.ai_calls} / ${usd(report.estimated_microusd)}`],
    ["Provider switches", report.switches.length], ["Later observations", report.observed_after_review.length],
    ["Recorded issues", Object.entries(report.failures).map(([key, value]) => `${title(key)} (${value})`).join(", ") || "None recorded"],
    ["Offline review", report.suggestions.join(" ") || "—"]]);
}

async function selectReport() {
  reportId = $("live-reports").value;
  setExport(reportId || state?.report?.id);
  renderReport(reportId ? await api(`workstation/report/${encodeURIComponent(reportId)}`) : state?.report);
}
function setExport(identifier) {
  for (const format of ["csv", "json"]) {
    const link = $("live-" + format);
    link.hidden = !identifier;
    if (identifier) link.href = `/api/workstation/report/${encodeURIComponent(identifier)}?format=${format}`;
  }
}

async function decision(id, kind = "decision") {
  opener = document.activeElement;
  const data = await api(`workstation/${kind}/${id}`);
  if (!isOpen()) return;
  const box = drawer;
  const head = node("div", null, "panel-head");
  const titleLine = node("h2", [data.name, data.symbol, data.order ? "Paper fill" : data.opportunity?.state || data.action].filter(Boolean).join(" · "));
  titleLine.id = "live-decision-heading";
  head.append(titleLine, button("Close", () => box.close()));
  const content = node("div", null, "live-decision-copy");
  const order = data.order;
  content.append(node("p", [date(Date.parse(data.created_at)), data.opportunity?.strategy, data.opportunity?.reason].filter(Boolean).join(" · ")));
  const diagnostics = data.candidate_details;
  if (diagnostics) {
    if (diagnostics.reason_code) content.append(node("strong", title(diagnostics.reason_code)));
    if (diagnostics.evidence_missing?.length) content.append(node("p", `Missing evidence ${diagnostics.evidence_missing.join(", ")}`));
    const recorded = Object.entries(diagnostics).filter(([name]) => name.endsWith("_ms"));
    if (recorded.length) {
      const times = node("details", null, "audit-details");
      times.append(node("summary", "Stage timings"));
      for (const [name, value] of recorded) times.append(node("p", `${title(name.replace(/_ms$/, ""))} · ${value} ms`));
      content.append(times);
    }
  }
  if (order) content.append(node("p", `${order.quantity} shares at ${money(order.price_paise)} · Amount ${money(order.price_paise * order.quantity)} · Charges ${money(order.fee_paise)}${order.stop ? ` · Stop ${money(order.stop * 100)} · Target ${money(order.target * 100)}` : ""}`));
  for (const item of data.reports) content.append(node("p", `${item.agent} · ${item.verdict}${item.duration_ms == null ? "" : ` · ${item.duration_ms} ms`} · ${item.rationale || "Incomplete"}`));
  for (const model of data.models) content.append(node("p", `${model.agent} · ${model.provider} / ${model.model}`));
  if (data.price_trace?.length) {
    content.append(node("h3", "Price and latency by stage"));
    for (const stage of data.price_trace) {
      const market = stage.market_at ? ` · Market ${date(stage.market_at * 1000)}` : "";
      const elapsed = stage.elapsed_ms == null ? "" : ` · +${stage.elapsed_ms} ms`;
      const change = stage.observed_price_change_paise == null ? "" : ` · Price change ${money(stage.observed_price_change_paise)}`;
      const book = stage.spread_paise == null ? "" : ` · Bid ${money(stage.bid_paise)} / ask ${money(stage.ask_paise)}`;
      content.append(node("p", `${title(stage.stage)} · ${date(stage.recorded_at * 1000)} · ${money(stage.price_paise)}${elapsed}${change}${book}${market}`));
    }
  }
  for (const reference of data.opportunity?.evidence_links || []) {
    try {
      const url = new URL(reference.ref);
      if (url.protocol !== "https:") continue;
      const link = node("a", `${url.hostname} · ${reference.published_at?.slice(0, 10) || "Public source"}`);
      link.href = url.href; link.target = "_blank"; link.rel = "noopener noreferrer";
      content.append(link);
    } catch { /* Ignore invalid upstream URLs. */ }
  }
  box.replaceChildren(head, content);
  if (!box.open) box.showModal();
}
drawer.addEventListener("close", () => {
  if (isOpen() && opener?.isConnected) opener.focus({ preventScroll: true });
});

function fillNotificationSettings(config, desktopStatus) {
  for (const [key, value] of Object.entries({ desktop: config.desktop, sound: config.sound, dnd: config.do_not_disturb })) $("live-notify-" + key).checked = value;
  $("live-notify-min").value = config.minimum_severity;
  $("live-notify-frequency").value = config.frequency_seconds;
  $("live-notify-pnl").value = config.pnl_alert_rupees;
  for (const field of $("live-notify-categories").querySelectorAll("input")) field.checked = !config.muted.includes(field.value);
  write("live-desktop", config.desktop ? `Desktop ${title(desktopStatus || "enabled")}` : "Desktop off");
  $("live-test-alert").disabled = !config.desktop || config.do_not_disturb;
}

async function render(fill = false) {
  const snapshot = await read("workstation/state", { maxAge: fill ? 800 : 0 });
  if (!isOpen()) return;
  state = snapshot;
  NexusStore.set("workstation", state);
  clockDelta = state.now - Date.now() / 1000;
  write("live-session-state", title(state.session.state));
  write("live-regime", state.scan.market_regime ? title(state.scan.market_regime) : "Regime unavailable");
  write("live-market-link", `${title(state.connection)} · ${title(state.market_data)}`);
  const attempted = state.scan.attempt_coverage ?? state.scan.coverage;
  write("live-coverage", attempted == null ? "—" : `${attempted}%`);
  write("live-scan-detail", state.scan.eligible == null ? "No session scan yet" : `${state.scan.attempted.toLocaleString("en-IN")} / ${state.scan.eligible.toLocaleString("en-IN")}`);
  const running = Object.entries(state.agents).filter(([, value]) => value.symbol);
  write("live-active-agents", running.length);
  write("live-positions", state.open_positions);
  write("live-cash", money(state.cash_paise));
  write("live-pnl", money(state.report?.realized_paise));
  renderClock();
  $("live-pause").disabled = !["ACTIVE", "PAUSED"].includes(state.session.state);
  write("live-pause", state.session.state === "PAUSED" ? "Resume session" : "Pause new entries");
  $("live-stop").disabled = state.emergency_stop;
  write("live-stop", state.emergency_stop ? "Emergency stop active" : "Emergency stop");
  pairs("live-overview", [["Strategy", state.session.strategy], ["Positions at cost", money(state.invested_paise)],
    ["Unrealized P&L", money(state.unrealized_paise)], ["Shortlist total", state.report?.discovered ?? 0],
    ["Reviewed with AI", state.report?.ai_reviewed ?? 0], ["Approved or filled", (state.report?.states?.APPROVED || 0) + (state.report?.states?.FILLED || 0)],
    ["Rejected or expired", (state.report?.states?.REJECTED || 0) + (state.report?.states?.EXPIRED || 0)],
    ["Shortlist status", state.admission?.reason || (state.admission ? `${state.admission.used} / ${state.admission.limit} daily slots` : "No active shortlist pass")],
    ["Free AI calls / held / complete reviews", state.admission ? `${state.admission.remaining_ai_calls ?? "—"} / ${state.admission.reserved_ai_calls ?? "—"} / ${state.admission.complete_reviews_remaining ?? "—"}` : "—"],
    ["Estimated AI expenditure", usd(state.report?.estimated_microusd)],
    ["Provider status", Object.entries(state.providers).map(([name, data]) => `${name} · ${data.status}`).join(", ") || "No recent requests"]]);
  pairs("live-compact-candidate", [["Under research", [...new Set(running.map(([, info]) => info.symbol))].join(", ") || "None"],
    ["Processing", running.map(([name]) => name).join(", ") || "Idle"]]);
  if (isCompact()) { showFeed(); return; }
  const research = state.research;
  pairs("live-research-progress", [["Research status", title(research?.run?.state || "idle")],
    ["Research jobs", research?.active_jobs?.map((job) => `${job.mode === "individual" ? job.symbol : title(job.mode)} · ${title(job.state)}`).join(", ") || "None"],
    ["Historical instruments scanned", research?.counts?.scanned || 0], ["Complete AI analyses", research?.run?.analyses_complete || 0],
    ["Partial AI analyses", research?.run?.analyses_partial || 0], ["Failed AI analyses", research?.run?.analyses_failed || 0],
    ["Validated specialist votes", research?.run?.votes_validated || 0],
    ["Specialist status", research?.run?.failure_reason === "no_eligible_model" ? "No eligible model" : research?.review_status || "No active research session"],
    ["Current task", research?.current_task?.symbol || research?.current_task?.kind],
    ["Active analysts", research?.agents?.map((item) => `${item.role} · ${item.symbol}`).join(", ") || "None"],
    ["Provider requests sent", research?.run?.requests_dispatched || 0], ["Provider responses parsed", research?.run?.responses_parsed || 0]]);
  const activeJobs = research?.active_jobs || [];
  const jobs = activeJobs.length ? activeJobs : research?.run ? [research.run] : [];
  table("live-research-jobs", ["Job / status", "Requests sent", "Responses parsed", "Votes validated", "Complete", "Partial", "Failed"],
    jobs.map((item) => [(`${item.symbol ? displayLabel(item.symbol) : item.settings?.symbols?.length === 1
      ? displayLabel(item.settings.symbols[0]) : title(item.mode || item.settings?.mode)} · ${title(item.state)}`),
    item.requests_dispatched, item.responses_parsed, item.votes_validated, item.analyses_complete, item.analyses_partial,
    item.analyses_failed]), "No research job history.");
  table("live-agent-table", ["Agent", "Task", "Stock", "Started (IST)", "Elapsed", "Provider / model", "Last reviewed outcome"], Object.entries(state.agents).map(([name, item]) => [name,
    item.symbol ? (name === "Risk Guardian" ? "Validating entry" : name === "Main Brain" ? "Collecting evidence" : "Review in progress") : "Idle", displayLabel(item.symbol),
    date(item.started * 1000), item.elapsed == null ? null : `${item.elapsed}s`, item.route ? `${item.route.provider} / ${item.route.model}` :
      item.last_route ? `Last · ${item.last_route.provider} / ${item.last_route.model}` : null,
    item.last ? `${item.last.disposition} · ${item.last.summary.slice(0, 140)}` : "—"]), "No active analyst work.");
  table("live-opportunities", ["Symbol", "Status", "Rank score", "Discovered (IST)", "Reason", "Details"], state.opportunities.map((item) => [
    displayLabel(item.symbol), title(item.state), item.rating, date(item.discovered * 1000), item.reason,
    item.decision_id ? button("Decision", () => decision(item.decision_id)) : "—"]), "No shortlisted opportunities for this session.");
  const adm = state.admission;
  const recent = state.opportunities.find(item => item.reason);
  write("live-no-entry", state.emergency_stop ? "Emergency stop is active. New paper entries are blocked." :
    state.session.state === "IDLE" ? "No trading session is authorized." : state.session.mode === "monitor" ? "Monitor-only session. Paper entries are disabled." :
    state.session.state !== "ACTIVE" ? `Session ${title(state.session.state).toLowerCase()}. New entries are closed.` :
    state.engine_error ? "Trading engine needs attention. See System health." : adm?.reason ?? recent?.reason ?? "No decision reason has been recorded yet.");
  const droppedText = adm?.dropped_candidates?.length
    ? adm.dropped_candidates.slice(0, 8).map((item) => `${displayLabel(item.symbol)} (${item.reason})`).join(", ")
    : "None";
  pairs("live-filters", [["Quote requests attempted", state.scan.attempted], ["WebSocket equity subscriptions", state.monitored.length],
    ["Active / no recent trade / feed stale / unavailable", `${state.scan.fresh ?? "—"} / ${state.scan.illiquid ?? "—"} / ${state.scan.feed_stale ?? state.scan.stale ?? "—"} / ${state.scan.missing ?? "—"}`],
    ["Scanning now", state.scan.batch.join(", ") || "Between quote batches"],
    ["Safety caps (used / limit · AI remaining)", adm ? `${adm.used} / ${adm.limit} · ${adm.remaining_ai_calls} AI calls` : "—"],
    ["Dropped / evicted candidates", adm ? `${adm.dropped_count ?? 0} · ${droppedText}` : "—"],
    ...Object.entries(state.scan.filters)]);
  write("live-monitored", state.monitored.join(", ") || "No confirmed subscription requests.");
  if (fill) {
    reportId = "";
    $("live-reports").replaceChildren(option("", "Current / latest"), ...state.sessions.map((item) => option(item.id, `${item.trading_day} · ${title(item.state)} · ${item.id.slice(0, 6)}`)));
  }
  if (!reportId) { setExport(state.report?.id); renderReport(state.report); }
}

function connect(generation) {
  if (!isOpen() || generation !== streamGeneration) return;
  const scheme = location.protocol === "https:" ? "wss:" : "ws:";
  socket = new WebSocket(`${scheme}//${location.host}/api/workstation/stream?after=${cursor}`);
  socket.onopen = () => { if (generation === streamGeneration) write("live-link", "Live updates connected"); };
  socket.onmessage = (message) => { if (generation === streamGeneration) merge(JSON.parse(message.data)); };
  socket.onclose = () => {
    if (generation !== streamGeneration) return;
    write("live-link", "Reconnecting…");
    reconnectId = setTimeout(() => connect(generation), 2000);
  };
}
function retireSocket() {
  const previous = socket;
  socket = null;
  if (!previous || previous.readyState === WebSocket.CLOSED) return;
  retiredStream = new Promise(resolve => {
    previous.addEventListener("close", resolve, { once: true });
    if (previous.readyState === WebSocket.CONNECTING) {
      previous.addEventListener("open", () => previous.close(), { once: true });
    } else {
      previous.close();
    }
  });
}

async function navigate() {
  const generation = ++streamGeneration;
  clearTimeout(reconnectId);
  retireSocket();
  if (drawer.open) drawer.close();
  if (NexusStore.getPage() === "notifications") {
    const snapshot = await read("workstation/state");
    if (NexusStore.getPage() === "notifications") fillNotificationSettings(snapshot.notifications, snapshot.desktop_status);
    return;
  }
  if (!isOpen()) return;
  $("live-open-monitor").hidden = isCompact();
  $("live-open-full").hidden = !isCompact();
  $("live-feed-controls").hidden = isCompact();
  await Promise.all([render(true), api("workstation/events").then((data) => {
    if (generation === streamGeneration) merge(data);
  })]);
  await retiredStream;
  if (generation !== streamGeneration || !isOpen()) return;
  showFeed();
  connect(generation);
}

$("live-category").append(...Object.entries(labels).map(([key, value]) => option(key, value)));
for (const [key, value] of Object.entries(labels)) {
  const label = node("label", value);
  const input = node("input"); input.type = "checkbox"; input.value = key;
  label.prepend(input); $("live-notify-categories").append(label);
}
for (const id of ["live-severity", "live-category"]) $(id).addEventListener("change", showFeed);
$("live-read").addEventListener("click", () => mark().catch((error) => write("live-message", error.message)));
$("live-older").addEventListener("click", async () => {
  const oldest = events.size ? Math.min(...events.keys()) : 0;
  if (!oldest) return;
  try { merge(await api(`workstation/events?before=${oldest}`), false); }
  catch (error) { write("live-message", error.message); }
});
$("live-open-monitor").addEventListener("click", (event) => {
  const opened = window.open(event.currentTarget.href, "nexus-monitor", "popup,width=490,height=690");
  if (opened) { event.preventDefault(); opened.opener = null; }
});
$("live-pause").addEventListener("click", async () => {
  const action = state.session.state === "PAUSED" ? "resume" : "pause";
  if (action === "resume" && !await window.nexusConfirm("Resume session", "Resume the current paper session?")) return;
  try { await api(`sessions/${state.session.id}/action`, "POST", { action }); await render(); }
  catch (error) { write("live-message", error.message); }
});
$("live-stop").addEventListener("click", async () => {
  if (!await window.nexusConfirm("Emergency stop", "Activate the emergency stop for new entries?")) return;
  try { await api("emergency-stop", "POST", { active: true }); await render(); }
  catch (error) { write("live-message", error.message); }
});
$("live-reports").addEventListener("change", () => selectReport().catch((error) => write("live-message", error.message)));
$("live-notifications").addEventListener("submit", async (event) => {
  event.preventDefault();
  const payload = { desktop: $("live-notify-desktop").checked, sound: $("live-notify-sound").checked,
    do_not_disturb: $("live-notify-dnd").checked, minimum_severity: Number($("live-notify-min").value),
    frequency_seconds: $("live-notify-frequency").valueAsNumber, pnl_alert_rupees: $("live-notify-pnl").valueAsNumber,
    muted: [...$("live-notify-categories").querySelectorAll("input:not(:checked)")].map((input) => input.value) };
  try { await api("workstation/notifications", "PUT", payload); const value = await read("workstation/state", { refresh: true });
    fillNotificationSettings(value.notifications, value.desktop_status); write("notification-message", "Notification preferences saved."); }
  catch (error) { write("notification-message", error.message); }
});
$("live-test-alert").addEventListener("click", async () => {
  try { await api("workstation/notifications/test", "POST"); write("notification-message", "Test alert submitted to Windows."); }
  catch (error) { write("notification-message", error.message); }
});
const showError = error => write(NexusStore.getPage() === "notifications" ? "notification-message" : "live-message", error.message);
NexusStore.subscribe("page", () => navigate().catch(showError));
NexusStore.registerPoller("activity", () => socket ? render().catch(showError) : undefined, 5000, ["live", "monitor"]);
NexusStore.registerPoller("activity-clock", renderClock, 1000, ["live", "monitor"]);
navigate().catch(showError);
