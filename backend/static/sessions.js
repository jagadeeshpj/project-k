import { NexusStore, read } from "./nexus-store.js";

const $ = (id) => document.getElementById(id);
const text = (id, value) => { $(id).textContent = value; };
const date = new Intl.DateTimeFormat("en-IN", { dateStyle: "short", timeStyle: "medium", timeZone: "Asia/Kolkata" });
const money = new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR" });
const iso = (value) => value ? date.format(new Date(value * 1000)) : "—";
const rupees = (value) => value == null ? "—" : money.format(value / 100);
const usd = (value) => value == null ? "—" : "$" + (value / 1e6).toFixed(4);
const duration = (seconds) => {
  if (seconds == null) return "—";
  const total = Math.max(0, seconds);
  return [Math.floor(total / 3600), Math.floor(total % 3600 / 60), total % 60].map((n) => String(n).padStart(2, "0")).join(":");
};
const inputs = ["custom_minutes", "winddown_minutes", "capital_rupees", "max_daily_loss_rupees", "max_position_risk_rupees", "ai_calls",
  "ai_paid_usd", "ai_daily_usd", "ai_monthly_usd"];
const manualPermissions = ["manual_buy", "manual_sell"];
const selectors = ["duration", "mode", "strategy", "end_policy", "intraday_entry_end", "intraday_square_off"];
const limits = ["backup_hours", "retain_backups", "min_free_mb"];
let current;
let clockOffset = 0;
let busy = false;

async function api(path, method = "GET", body) {
  const options = { method, cache: "no-store" };
  if (body !== undefined) {
    options.headers = { "Content-Type": "application/json" };
    options.body = JSON.stringify(body);
  }
  const response = await fetch("/api/" + path, options);
  const result = await response.json();
  if (!response.ok) throw new Error(typeof result.detail === "string" ? result.detail : "Check the supplied fields.");
  return result;
}

function node(tag, label, css) {
  const element = document.createElement(tag);
  if (label != null) element.textContent = label;
  if (css) element.className = css;
  return element;
}

function checkpointDetails(value) {
  if (value == null || value === "") return null;
  const details = node("details", null, "audit-details");
  details.append(node("summary", "Checkpoint details"), node("pre", typeof value === "string" ? value : JSON.stringify(value, null, 2)));
  return details;
}

function definitions(id, pairs) {
  $(id).replaceChildren(...pairs.flatMap(([key, value]) => [node("span", key), node("strong", value ?? "—")]));
}

function table(id, headers, rows, message) {
  const container = $(id);
  if (!rows.length) {
    container.replaceChildren(node("p", message, "empty"));
    return;
  }
  const grid = node("table");
  const top = grid.createTHead().insertRow();
  for (const header of headers) {
    const item = node("th", header);
    item.scope = "col";
    top.append(item);
  }
  const body = grid.createTBody();
  for (const cells of rows) {
    const row = body.insertRow();
    for (const value of cells) {
      const cell = row.insertCell();
      if (value instanceof Node) cell.append(value);
      else cell.textContent = value ?? "—";
    }
  }
  container.replaceChildren(grid);
}

function renderClock() {
  const now = Math.floor(Date.now() / 1000 + clockOffset);
  text("sessions-countdown", duration(current && current.ends - now));
  text("sessions-entry", duration(current && (current.state === "ACTIVE" ? current.entry_cutoff - now : 0)));
}

function sessionMode() {
  $("session-custom-label").hidden = $("session-duration").value !== "custom";
  $("session-manual-permissions").hidden = $("session-mode").value !== "paper";
}
$("session-duration").addEventListener("change", sessionMode);
$("session-mode").addEventListener("change", sessionMode);

async function sessionView(fill) {
  const [view, engine, usage] = await Promise.all([read("sessions", { maxAge: fill ? 800 : 0 }), read("engine"), read("usage")]);
  if (NexusStore.getPage() !== "session") return;
  NexusStore.set("session", view.active);
  current = view.active;
  clockOffset = view.now - Math.floor(Date.now() / 1000);
  text("sessions-state", view.state.replaceAll("_", " "));
  document.querySelector(".session-workspace").dataset.status = view.state;
  text("sessions-ready", view.shutdown.replaceAll("_", " "));
  renderClock();
  const blockers = view.shutdown === "BLOCKED" ? [
    ["Shutdown blocker", view.research_active ? "Independent research is still running or paused. End research before closing the backend." :
      "Unresolved orders or open positions. Keep the backend and market feed running."],
  ] : [];
  definitions("sessions-details", [["Started (IST)", iso(current?.started)], ["Expected end (IST)", iso(current?.ends)],
    ["Entry cutoff (IST)", iso(current?.entry_cutoff)], ["Active agents", Object.keys(engine.active).join(", ") || "Idle"],
    ["Active candidates", [...new Set(Object.values(engine.active))].join(", ") || "None"],
    ["Pending research", view.tasks.queued || 0], ["Open positions", view.open_positions.length],
    ["Unresolved orders or reconciliation checks", view.unresolved], ["Session realized P&L", rupees(view.session_realized_paise)],
    ["Daily realized P&L", rupees(view.daily_realized_paise)], ["Session marked P&L", rupees(view.session_marked_paise)], ...blockers]);
  const rows = current ? usage.rows.filter((item) => item.session_id === current.id) : [];
  definitions("sessions-usage", [["Session AI requests", current ? `${rows.reduce((sum, item) => sum + item.calls, 0)} / ${current.settings.ai_calls}` : "—"],
    ["Session estimated AI expenditure", current ? usd(rows.reduce((sum, item) => sum + item.estimated_microusd, 0)) : "—"]]);
  for (const control of document.querySelectorAll("[data-session-action]")) {
    const action = control.dataset.sessionAction;
    control.disabled = busy || !current || view.state === "WIND_DOWN" || current.state === "ENDING" ||
      (action === "pause" && current.state !== "ACTIVE") || (action === "resume" && current.state !== "PAUSED");
  }
  $("sessions-start").disabled = busy || Boolean(current);
  $("sessions-end").disabled = busy || view.shutdown === "READY" || current?.state === "ENDING";
  if (fill) {
    const settings = view.effective_defaults || view.defaults;
    for (const field of [...inputs, ...selectors]) {
      if (settings[field] != null) $("session-" + field).value = settings[field];
      else if (field === "capital_rupees") $("session-" + field).value = "";
    }
    for (const field of manualPermissions) $("session-" + field).checked = settings[field] === true;
    $("session-symbols").value = settings.symbols.join(", ");
    sessionMode();
  }
  table("sessions-history", ["Date", "Session", "Started", "Ends", "State", "Fills", "Realized P&L"], view.recent.map((item) => {
    const summary = item.summary ? JSON.parse(item.summary) : {};
    return [item.trading_day, item.id.slice(0, 8), iso(item.started), iso(item.ended ?? item.ends), item.state,
      summary.fills, rupees(summary.realized_paise)];
  }), "No trading sessions yet.");
}

$("sessions-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  busy = true;
  $("sessions-start").disabled = true;
  text("sessions-message", "Checking market data, ledger and AI providers…");
  const config = Object.fromEntries(inputs.map((field) => {
    const el = $("session-" + field);
    return [field, el.value === "" ? null : el.valueAsNumber];
  }));
  for (const field of selectors) config[field] = $("session-" + field).value || null;
  for (const field of manualPermissions) config[field] = config.mode === "paper" && $("session-" + field).checked;
  config.symbols = $("session-symbols").value.split(",").map((symbol) => symbol.trim().toUpperCase()).filter(Boolean);
  try {
    const result = await api("sessions", "POST", config);
    text("sessions-message", "Session authorized · " + result.id.slice(0, 8));
  } catch (error) { text("sessions-message", error.message); }
  finally { busy = false; sessionView(false).catch(() => {}); }
});

for (const control of document.querySelectorAll("[data-session-action]")) control.addEventListener("click", async () => {
  if (!current || busy) return;
  busy = true;
  try {
    const action = control.dataset.sessionAction;
    await api("sessions/" + current.id + "/action", "POST", { action, minutes: $("sessions-extension").valueAsNumber || 30 });
    text("sessions-message", "Session updated.");
  } catch (error) { text("sessions-message", error.message); }
  finally { busy = false; sessionView(false).catch(() => {}); }
});
$("sessions-end").addEventListener("click", async () => {
  if (!await window.nexusConfirm("Prepare shutdown", "Disable new entries and prepare shutdown? Keep Nexus running until its readiness check passes.")) return;
  try {
    await api("recovery/prepare", "POST");
    text("sessions-message", "Shutdown preparation requested. Check readiness before closing the backend.");
    await sessionView(false);
  } catch (error) { text("sessions-message", error.message); }
});

async function memoryView() {
  const params = new URLSearchParams({ symbol: $("memory-symbol").value.trim().toUpperCase(),
    q: $("memory-query").value.trim(), agent: $("memory-agent").value });
  if ($("memory-since").value) params.set("since", String(Date.parse($("memory-since").value + "T00:00:00+05:30") / 1000));
  const rows = await api("memory?" + params);
  table("memory-results", ["Stored (IST)", "Symbol", "Agent", "Disposition", "Summary"],
    rows.map((item) => [iso(item.stored_at), item.symbol, item.agent, item.disposition, item.summary]), "No matching stored summaries.");
}
$("memory-form").addEventListener("submit", (event) => {
  event.preventDefault();
  memoryView().catch((error) => text("recovery-message", error.message));
});

async function recoveryView(fill = true) {
  const [view, recovery] = await Promise.all([api("sessions"), api("recovery")]);
  const verified = recovery.backups[0];
  definitions("recovery-diagnostics", [["Database size", (view.database_bytes / 1024).toFixed(1) + " KiB"],
    ["Free space", view.free_mb + " MB"], ["Backend uptime", duration(view.uptime_seconds)], ["Agent memory records", view.memory_records],
    ["Research cache entries", view.cache_entries], ["Recorded evidence cache hits", view.cache_hits],
    ["Stored evidence cache hit rate", view.cache_hit_ratio === null ? "—" : (view.cache_hit_ratio * 100).toFixed(1) + "%"],
    ["Cached specialist results reused", view.review_cache_hits],
    ["Recovered tasks needing new evidence", view.tasks.recovery_required || 0], ["Expired research tasks", view.tasks.expired || 0],
    ["Last verified backup", iso(verified?.created)], ["Shutdown readiness", view.shutdown]]);
  table("recovery-checkpoints", ["Worker", "State", "Checked (IST)", "Details"],
    view.checkpoints.map((item) => [item.worker, item.state, iso(item.checked_at), checkpointDetails(item.detail)]), "No worker checkpoints recorded.");
  if (fill) for (const field of limits) $("recovery-" + field).value = recovery.settings[field];
  table("recovery-backups", ["Created (IST)", "Backup", "Reason", "Bytes", "Restore check"], recovery.backups.map((item) => {
    const verify = node("button", "Verify isolated restore");
    verify.addEventListener("click", async () => {
      verify.disabled = true;
      try {
        const result = await api("recovery/verify/" + encodeURIComponent(item.name), "POST");
        text("recovery-message", "Verified isolated copy · " + result.copy);
      } catch (error) { text("recovery-message", error.message); }
      finally { verify.disabled = false; }
    });
    return [iso(item.created), item.name, item.label, item.bytes, verify];
  }), "No verified backups yet.");
}
$("recovery-refresh").addEventListener("click", () => Promise.all([recoveryView(), memoryView()]).catch((error) => text("recovery-message", error.message)));
$("recovery-backup").addEventListener("click", async () => {
  $("recovery-backup").disabled = true;
  try {
    const result = await api("recovery/backup", "POST");
    text("recovery-message", "Backup verified · " + result.name);
    await recoveryView(false);
  } catch (error) { text("recovery-message", error.message); }
  finally { $("recovery-backup").disabled = false; }
});
$("recovery-settings-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    await api("recovery/settings", "PUT", Object.fromEntries(limits.map((field) => [field, $("recovery-" + field).valueAsNumber])));
    text("recovery-message", "Recovery preferences saved.");
  } catch (error) { text("recovery-message", error.message); }
});

async function usageView() {
  const { rows, totals } = await api("usage");
  const today = totals.filter((item) => item.period === "today");
  const sum = (items, field) => items.reduce((total, item) => total + item[field], 0);
  definitions("usage-totals", [["Requests today / month", `${sum(today, "calls")} / ${sum(totals, "calls")}`],
    ["Input tokens today / month", `${sum(today, "input_tokens")} / ${sum(totals, "input_tokens")}`],
    ["Output tokens today / month", `${sum(today, "output_tokens")} / ${sum(totals, "output_tokens")}`],
    ["Reported cached tokens this month", sum(totals, "cached_tokens")],
    ["Estimated cost today / month", `${usd(sum(today, "estimated_microusd"))} / ${usd(sum(totals, "estimated_microusd"))}`]]);
  table("usage-results", ["Trading day", "Session", "Agent", "Symbol", "Provider", "Allowance used", "Dispatch recorded", "Responses", "Incomplete", "Input",
    "Output", "Cached", "Reasoning", "Avg latency (ms)", "Estimated USD"],
  rows.map((item) => [item.day, item.session_id.slice(0, 8), item.agent, item.symbol, item.provider, item.calls,
    item.dispatched, item.responses, item.incomplete_calls, item.input_tokens, item.output_tokens, item.cached_tokens, item.reasoning_tokens,
    item.average_latency_ms, usd(item.estimated_microusd)]), "No session AI requests this month.");
}
$("usage-refresh").addEventListener("click", () => usageView().catch((error) => text("usage-results", error.message)));

function navigate() {
  const page = window.NexusStore?.getPage?.() || "";
  if (page === "session") {
    sessionView(true).catch((error) => text("sessions-message", error.message));
    refreshAIReadiness();
  }
  const recVisible = document.querySelector('section[data-views="recovery"]')?.hidden === false;
  if (["recovery", "settings", "system"].includes(page) || page.startsWith("settings") || recVisible) {
    Promise.all([recoveryView(), memoryView()]).catch((error) => text("recovery-message", error.message));
  }
  if (["usage", "ai-router", "providers", "settings"].includes(page) || location.hash.startsWith("#settings")) {
    usageView().catch((error) => text("usage-results", error.message));
  }
}

async function refreshAIReadiness() {
  const banner = $("session-ai-readiness");
  banner.hidden = false;
  banner.replaceChildren(node("p", "Checking AI research readiness…"));
  try {
    const result = await api("ai-router/readiness");
    const link = node("a", "Open AI Router");
    link.href = "#ai-router";
    const ready = result.can_run_full_research;
    const title = ready ? `AI routes configured · ${result.eligible_models} eligible model(s)`
      : result.registered_models ? "AI research routes are blocked" : "AI research unavailable · no model registered";
    banner.replaceChildren(node("strong", title, ready ? "up" : result.registered_models ? "warning" : "down"),
      node("p", result.suggestion));
    for (const item of result.agents_blocked) banner.append(node("p", `${item.agent} · ${item.reason}`));
    banner.append(link);
  } catch (error) {
    banner.replaceChildren(node("p", "AI readiness unavailable · " + error.message, "down"));
  }
}
window.addEventListener("hashchange", navigate);
window.addEventListener("nexus:view", navigate);
window.NexusStore.registerPoller("session-clock", renderClock, 1000, ["session"]);
if (window.NexusStore) {
  window.NexusStore.registerPoller("sessions", () => { if (!busy) return sessionView(false); }, 4000, ["session"]);
} else {
  setInterval(() => { if (window.NexusStore.getPage() === "session" && !busy) sessionView(false).catch(() => {}); }, 4000);
}
navigate();
