import { mountShortlistPanel } from "/assets/ws/shortlist-panel.js";
import { h, onView, poll, safeRead, panel, table, metric, badge, stateMsg, fmtNum, fmtMoney, fmtPct, tone } from "/assets/ws/ui.js";

// Mission Control (#mission): Concept A layout (metrics, pipeline, mission/feed, radar, guardian) with C's briefing rows.
// Read-only except the primary actions, which call the same POST endpoints as legacy sessions.js / research.js.

const POLL_MS = 20000;
const IST = "Asia/Kolkata";
const int = v => (v == null || Number.isNaN(+v) ? "—" : (+v).toLocaleString("en-IN"));
const clock = sec => new Date(sec * 1000).toLocaleTimeString("en-IN", { hour12: false, timeZone: IST });
const pretty = s => String(s ?? "").replaceAll("_", " ");
const ACTION_KIND = { BUY: "pos", SELL: "neg", HOLD: "info", WAIT: "warn", REJECT: "neg" };

let ui = null; // region elements, built once so polling never steals focus from buttons
let last = {}; // latest successful payloads
let confirmStop = false;
let busy = false;

async function post(path, body) {
  const r = await fetch(`/api/${path}`, { method: "POST", cache: "no-store",
    ...(body !== undefined ? { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) } : {}) });
  let data = null;
  try { data = await r.json(); } catch { /* empty body */ }
  if (!r.ok) {
    const d = data?.detail;
    throw new Error(Array.isArray(d) ? d.map(e => e.msg).join(". ") : typeof d === "string" ? d : `Request refused (${r.status})`);
  }
  return data;
}

function say(msg, bad = false) {
  ui.msg.className = `mission-msg ${bad ? "bad" : ""}`;
  ui.msg.textContent = msg;
}

async function act(label, fn) {
  if (busy) return;
  busy = true; confirmStop = false; paintActions();
  say(`${label}…`);
  try { say(await fn()); } catch (e) { say(e.message, true); }
  finally { busy = false; await refresh(true); }
}

const sessionState = () => last.ws?.session?.state ?? "IDLE";
const sessionLive = () => ["ACTIVE", "PAUSED", "WIND_DOWN"].includes(sessionState());

function startSession() {
  return act("Starting session", async () => {
    const view = await (await fetch("/api/sessions", { cache: "no-store" })).json();
    const r = await post("sessions", view.defaults ?? {});
    return `Session started (${String(r.id).slice(0, 8)}), mode ${view.defaults?.mode ?? "default"}.`;
  });
}
const sessionAction = (action, label) => act(label, async () => {
  await post(`sessions/${last.ws.session.id}/action`, { action, minutes: 30 });
  return `Session ${action} applied.`;
});
const startResearch = () => act("Starting research", async () => {
  const r = await post("research/sessions", {});
  return `Research started (${String(r.research_id).slice(0, 8)}).`;
});

function btn(label, onclick, { primary, danger, disabled, id } = {}) {
  return h("button", { type: "button", id, class: `ws-btn ${primary ? "primary" : ""} ${danger ? "danger" : ""}`, disabled: disabled || busy, onclick }, label);
}

function paintActions() {
  const state = sessionState(), live = sessionLive();
  const stopping = confirmStop && live;
  ui.actions.replaceChildren(
    btn("Start research", startResearch, { id: "m-research" }),
    btn("Start session", startSession, { id: "m-start", disabled: live || state === "ENDING" }),
    state === "PAUSED"
      ? btn("Resume session", () => sessionAction("resume", "Resuming session"), { id: "m-resume" })
      : btn("Pause new entries", () => sessionAction("pause", "Pausing session"), { id: "m-pause", disabled: state !== "ACTIVE" }),
    stopping
      ? h("span", { class: "mission-confirm", role: "group", "aria-label": "Confirm stop" },
          "Stop the session?",
          btn("Confirm stop", () => sessionAction("end", "Stopping session"), { danger: true, id: "m-stop-yes" }),
          btn("Cancel", () => { confirmStop = false; paintActions(); }, { id: "m-stop-no" }))
      : btn("Stop session", () => { confirmStop = true; paintActions(); ui.actions.querySelector("#m-stop-no")?.focus(); }, { id: "m-stop", disabled: !live }),
    btn("Ask NEXUS", () => window.dispatchEvent(new CustomEvent("nexus:buddy-open", { detail: { source: "mission" } })), { id: "m-ask", primary: true }));
}

const tile = (label, value, note, kind) => {
  const el = metric(label, value, kind);
  el.append(h("small", {}, note || ""));
  return el;
};

function paintMetrics() {
  const { dash, ws, dec } = last;
  const sess = ws?.session;
  const realized = dash ? dash.realized_net_paise / 100 : null;
  const unreal = ws && ws.unrealized_paise != null ? ws.unrealized_paise / 100 : null;
  const pnl = realized == null ? null : realized + (unreal ?? 0);
  const today = new Date().toLocaleDateString("en-CA", { timeZone: IST });
  const todays = Array.isArray(dec) ? dec.filter(d => new Date(d.created_at).toLocaleDateString("en-CA", { timeZone: IST }) === today).length : null;
  const agentsBusy = ws ? Object.values(ws.agents ?? {}).filter(a => a.symbol).length : null;
  const jobs = last.research?.active_jobs?.filter(j => j.state === "RUNNING").length ?? null;
  const tasks = agentsBusy == null && jobs == null ? null : (agentsBusy ?? 0) + (jobs ?? 0);
  ui.metrics.replaceChildren(
    tile("Equity", dash ? fmtMoney(dash.equity) : "—", dash ? (dash.equity == null ? "Marks unavailable (stale or missing quotes)" : `${dash.quote_source} quotes`) : "Portfolio unavailable", ""),
    tile("Cash", dash ? fmtMoney(dash.cash) : "—", dash ? `Available ${fmtMoney(dash.available_cash_paise / 100)}` : "Portfolio unavailable"),
    tile("P&L", pnl == null ? "—" : fmtMoney(pnl), pnl == null ? "Portfolio unavailable" : `Realized ${fmtMoney(realized)} · unrealized ${unreal == null ? "unavailable" : fmtMoney(unreal)}`, tone(pnl)),
    tile("Open positions", dash ? int(dash.positions.length) : "—", dash ? `Protection managed: ${int(ws?.protection?.managed)}` : "Portfolio unavailable"),
    tile("Session", sess ? pretty(sess.state) : "—", sess?.ends && sessionLive() ? `Ends ${clock(sess.ends)} IST · ${sess.mode ?? ""}` : ws ? "No active trading session" : "Session state unavailable"),
    tile("AI tasks running", int(tasks), tasks == null ? "Activity API unavailable" : `${int(agentsBusy)} specialists · ${int(jobs)} research runs`),
    tile("Symbols tracked", ws ? int(ws.monitored?.length) : "—", ws ? (ws.monitored?.length ? `Feed ${pretty(ws.connection)}` : `No streaming subscriptions (feed ${pretty(ws.connection)})`) : "Activity API unavailable"),
    tile("Decisions today", int(todays), todays == null ? "Decision history unavailable" : "AI consensus decisions recorded today (IST)"));
}

function paintPipeline() {
  const { disc, ws, research } = last;
  const cov = disc?.coverage, st = ws?.report?.states, c = research?.counts;
  const hasRun = research?.run && c;
  const stages = [
    ["Universe", cov?.universe, "catalog listings", disc ? null : "Discovery API unavailable"],
    ["Eligible", cov?.eligible, "in discovery scope", disc ? null : "Discovery API unavailable"],
    ["Attempted", cov?.scanned, "listings attempted today", disc ? null : "Discovery API unavailable"],
    ["Researched", hasRun ? c.analysed : ws?.report?.ai_reviewed, hasRun ? "latest research run" : "AI reviewed this session", hasRun || ws?.report ? null : "No research run or session yet"],
    ["Qualified", hasRun ? c.risk_approved : st?.VALIDATED ?? (ws?.report ? 0 : null), hasRun ? "risk approved" : "validated this session", hasRun || ws?.report ? null : "No research run or session yet"],
    ["Blocked", ws?.report ? (st?.REJECTED ?? 0) + (st?.EXPIRED ?? 0) : null, "rejected or expired this session", ws?.report ? null : "No session report yet"]];
  ui.pipeline.replaceChildren(...stages.flatMap(([name, value, src, why], i) => [
    i ? h("span", { class: "pipe-arrow", "aria-hidden": "true" }, "→") : null,
    h("li", { class: `pipe-stage ${name === "Blocked" ? "blocked" : ""}` },
      h("span", {}, name), h("strong", {}, int(value)), h("small", {}, value == null ? `Unavailable: ${why ?? "not reported"}` : src))].filter(Boolean)));
}

function eventKind(e) { return e.severity >= 3 ? "neg" : e.severity === 2 ? "warn" : "info"; }

function paintActivity() {
  const { ws, research: rs, events } = last;
  const rows = [];
  if (ws) for (const [agent, a] of Object.entries(ws.agents ?? {})) if (a.symbol)
    rows.push(h("li", {}, badge("AI", "info"), h("strong", {}, `${agent}`), ` analysing ${a.symbol}`,
      h("small", {}, a.elapsed != null ? ` ${a.elapsed}s` : "", a.route?.provider ? ` · ${a.route.provider}` : "")));
  const jobs = rs?.active_jobs ?? [];
  const sel = rs?.run;
  for (const j of jobs) {
    const isSel = sel && j.id === sel.id, c = isSel ? rs.counts : null;
    const pct = c?.eligible ? Math.min(100, Math.round((c.scanned || 0) / c.eligible * 100)) : null;
    const stage = isSel ? (rs.current_task?.kind || rs.review_status) : j.task?.kind;
    rows.push(h("li", { class: "task" },
      badge("RESEARCH", "info"), h("strong", {}, ` ${pretty(j.mode)} · ${pretty(j.state)}`), ` ${j.id.slice(0, 8)}`,
      h("div", { class: "prog" },
        h("span", {}, `Stage: ${stage || "waiting for the scheduler"}${rs?.current_task?.symbol && isSel ? ` (${rs.current_task.symbol})` : ""}`),
        pct == null ? h("small", {}, "Progress unavailable: eligible count not yet known")
          : h("span", { class: "bar" }, h("progress", { max: 100, value: pct, "aria-label": `Research progress ${pct}%` }), ` ${pct}% (${int(c.scanned)} / ${int(c.eligible)} scanned)`))));
  }
  ui.tasks.replaceChildren(rows.length ? h("ul", { class: "mission-list" }, rows)
    : stateMsg(ws || rs ? "empty" : "unavailable", ws || rs ? "No AI tasks running. Start research or a session to see live work here." : "Activity APIs are unavailable."));
  const list = events?.events ?? [];
  ui.feed.replaceChildren(events == null ? stateMsg("unavailable", "Activity events unavailable.")
    : list.length ? h("ul", { class: "mission-list feed" }, list.slice(0, 12).map(e =>
        h("li", {}, h("time", { datetime: new Date(e.created).toISOString() }, clock(e.created / 1000)), badge(pretty(e.category), eventKind(e)), h("span", {}, e.message))))
    : stateMsg("empty", "No activity events recorded yet."));
}

function reasonOf(d) {
  const rs = d.reports ?? [];
  const pick = d.action === "BUY" ? [...rs].sort((a, b) => b.score - a.score)[0]
    : rs.find(r => r.verdict === "REJECT") ?? [...rs].sort((a, b) => b.score - a.score)[0];
  return pick ? `${pick.agent}: ${pick.rationale}` : "No specialist reports recorded.";
}

function paintBriefing() {
  const { dec, ws } = last;
  if (dec == null) { ui.briefing.replaceChildren(stateMsg("unavailable", "Decision history unavailable.")); return; }
  const items = dec.map(d => ({ t: Date.parse(d.created_at) / 1000, symbol: d.symbol, action: d.action, reason: reasonOf(d), score: d.score }));
  for (const o of ws?.opportunities ?? []) if (!o.decision_id && o.state === "REJECTED" && o.reason)
    items.push({ t: o.completed ?? o.discovered, symbol: o.symbol, action: "REJECT", reason: o.reason });
  items.sort((a, b) => b.t - a.t);
  ui.briefing.replaceChildren(items.length ? h("ul", { class: "mission-list briefing" }, items.slice(0, 8).map(i =>
    h("li", {}, h("a", { href: "#decisions", class: "brief-row", title: "Open in Decisions" },
      h("strong", {}, i.symbol), badge(i.action, ACTION_KIND[i.action] ?? ""), h("span", { class: "reason" }, i.reason))))) : stateMsg("empty", "No decisions recorded yet."));
}

function paintRadar() {
  const { opps, scan, dash } = last;
  let rows = opps?.rows ?? [], src = "Independent rankings";
  if (!rows.length && Array.isArray(scan) && scan.length) { rows = scan.map(r => ({ ...r, change: r.change_pct, technical: r.momentum_score, stage: "Scanner" })); src = `Scanner (${dash?.quote_source ?? "unknown"} quotes)`; }
  rows = rows.slice(0, 8);
  ui.radar.replaceChildren(opps == null && !rows.length ? stateMsg("unavailable", "Opportunity rankings unavailable.")
    : !rows.length ? stateMsg("empty", "No ranked opportunities yet. Discovery has not produced fresh candidates.")
    : table([
      { key: "symbol", label: "Symbol", render: r => h("a", { href: "#radar" }, r.symbol) },
      { key: "name", label: "Name" },
      { key: "price", label: "Price", num: true, render: r => fmtNum(r.price) },
      { key: "change", label: "Chg", num: true, render: r => h("span", { class: tone(r.change) }, fmtPct(r.change)) },
      { key: "score", label: "Score", num: true, render: r => fmtNum(r.composite_score ?? r.technical, 1) },
      { key: "stage", label: "Stage", render: r => r.stage ?? "—" }], rows, { caption: "Top opportunities" }));
  ui.radarSrc.textContent = `Source: ${src}`;
}

function paintGuardian() {
  const { dash, ws } = last;
  if (!dash) { ui.guardian.replaceChildren(stateMsg("unavailable", "Portfolio unavailable.")); return; }
  const rows = dash.positions.map(p => ({ ...p, pnl: p.mark == null ? null : (p.mark - p.average_price) * p.quantity,
    pct: p.mark == null ? null : (p.mark / p.average_price - 1) * 100 }));
  ui.guardian.replaceChildren(
    rows.length ? table([
      { key: "symbol", label: "Symbol", render: r => h("a", { href: "#guardian" }, r.symbol) },
      { key: "quantity", label: "Qty", num: true },
      { key: "average_price", label: "Avg", num: true, render: r => fmtNum(r.average_price) },
      { key: "mark", label: "Mark", num: true, render: r => r.mark == null ? "— (no fresh quote)" : fmtNum(r.mark) },
      { key: "pnl", label: "P&L", num: true, render: r => h("span", { class: tone(r.pnl) }, r.pnl == null ? "—" : `${fmtMoney(r.pnl)} (${fmtPct(r.pct)})`) }],
      rows, { caption: "Open positions" }) : stateMsg("empty", "No open positions."),
    ...(ws?.protection ? [h("p", { class: "mission-note" }, `Protective exits managed: ${ws.protection.managed}, waiting for live quotes: ${ws.protection.waiting}.`)] : []));
}

const PAINTERS = [paintMetrics, paintPipeline, paintActivity, paintBriefing, paintRadar, paintGuardian, paintActions];
let paintQueued = false;
function paintAll() {
  if (paintQueued) return;
  paintQueued = true;
  requestAnimationFrame(() => {
    paintQueued = false;
    for (const f of PAINTERS) f();
    if (confirmStop && !sessionLive()) confirmStop = false;
  });
}

// Per-endpoint cache TTL (ms): shared with every other reader via read()'s cache; poll runs every POLL_MS and coalesces.
// ponytail: scanner is only a fallback for an empty opportunity list, so it is fetched only then.
const TTL = { dashboard: POLL_MS - 500, "workstation/state": POLL_MS - 500, "workstation/events": 59000, "research/sessions": 59000,
  discovery: 59000, decisions: 59000, "opportunities?view=preliminary&limit=8": 59000, scanner: 59000 };

async function refresh(force = false) {
  if (!ui) return;
  const get = async (key, p) => {
    const data = (await safeRead(p, { maxAge: force === true ? 0 : TTL[p] })).data ?? null;
    last = { ...last, [key]: data };
    paintAll(); // progressive: each region fills as its data lands
    return data;
  };
  const [, , , , , , opps] = await Promise.all([["dash", "dashboard"], ["ws", "workstation/state"], ["events", "workstation/events"], ["research", "research/sessions"],
    ["disc", "discovery"], ["dec", "decisions"], ["opps", "opportunities?view=preliminary&limit=8"]].map(([k, p]) => get(k, p)));
  if (!opps?.rows?.length) await get("scan", "scanner"); else last = { ...last, scan: null };
  paintAll();
}

function build(root) {
  ui = {
    msg: h("p", { class: "mission-msg", role: "status", "aria-live": "polite" }),
    actions: h("div", { class: "mission-actions", role: "group", "aria-label": "Primary actions" }),
    metrics: h("div", { class: "ws-metrics mission-metrics" }),
    pipeline: h("ol", { class: "mission-pipeline", "aria-label": "Discovery pipeline" }),
    // Loading states paint with the first frame so the layout does not jump when data arrives (CLS) and LCP has content.
    briefing: h("div", {}, stateMsg("loading", "Loading decisions...")), tasks: h("div", {}, stateMsg("loading", "Loading AI activity. Running research, sessions and live tasks appear here as soon as the workstation answers.")),
    feed: h("div", {}, stateMsg("loading", "Loading events...")), radar: h("div", {}, stateMsg("loading", "Loading opportunities. Ranked candidates appear here once the latest discovery snapshot arrives.")),
    guardian: h("div", {}, stateMsg("loading", "Loading positions...")),
    radarSrc: h("small", { class: "mission-note" }),
  };
  root.replaceChildren(
    h("header", { class: "mission-head" }, ui.actions),
    ui.msg, ui.metrics,
    panel("Discovery pipeline", ui.pipeline),
    h("div", { class: "ws-grid mission-cols" },
      panel("Briefing: latest decisions", ui.briefing, { actions: [h("a", { href: "#decisions" }, "All decisions")] }),
      panel("Live AI activity", h("div", {}, ui.tasks, h("h3", { class: "mission-sub" }, "Event feed"), ui.feed))),
    h("div", { class: "ws-grid mission-cols" },
      panel("Top opportunities", h("div", {}, ui.radar, ui.radarSrc), { actions: [h("a", { href: "#radar" }, "Open radar")] }),
      panel("Guardian preview", ui.guardian, { actions: [h("a", { href: "#guardian" }, "Open guardian")] })));
  paintActions();
  // text skeleton so the first frame has real content (LCP); values stay "—" until data lands
  ui.metrics.replaceChildren(...["Equity", "Cash", "P&L", "Open positions", "Session", "AI tasks running", "Symbols tracked", "Decisions today"].map(l => tile(l, "—", "Loading…")));
}

onView("mission", root => {
  if (!ui || !root.contains(ui.actions)) build(root);
  return refresh();
});
poll("mission", () => refresh(), POLL_MS, "mission"); // registerPoller already skips hidden tabs and other workspaces

// ---- News activity block (self-contained; own onView + 30s poll, independent of the refresh cycle above) ----
const NEWS_MS = 30000;
const TIER = { CONFIRMED_CRITICAL: "Confirmed critical", SERIOUS_UNVERIFIED: "Serious, unverified", ORDINARY_UNVERIFIED: "Ordinary, unverified", MONITORING: "Monitoring" };
let newsBox = null, newsAt = 0;

function paintNews(activity, risks) {
  if (!newsBox) return;
  if (activity == null && risks == null) return newsBox.replaceChildren(stateMsg("unavailable", "News activity unavailable."));
  const stories = new Map();
  for (const e of activity?.events ?? []) { // newest first; fold the steps of one story+symbol into a row
    if (String(e.step).startsWith("review:")) continue;
    const key = `${e.story_id}:${e.symbol}`;
    const s = stories.get(key) ?? { symbol: e.symbol, waiting: e.waiting_for, steps: {} };
    s.steps[e.step] ??= e.message;
    stories.set(key, s);
  }
  const open = (risks?.risks ?? []).filter(r => r.tier !== "CLEARED");
  const byTier = Object.entries(TIER).map(([t, label]) => [label, open.filter(r => r.tier === t).length]);
  const rows = [...stories.values()].slice(0, 6);
  newsBox.replaceChildren(
    risks == null ? stateMsg("unavailable", "News risks unavailable.")
      : h("p", { class: "mission-note news-tiers" }, "Open news risks: ", byTier.map(([l, n]) => `${l} ${n}`).join(" · "), " ",
          h("a", { href: "#decisions/holds" }, "Holds and blocks")),
    rows.length ? h("ul", { class: "mission-list news-list" }, rows.map(s => {
      const decision = s.steps.risk ?? s.steps.reeval ?? s.steps.research ?? "No AI decision yet";
      return h("li", {}, badge(s.symbol || "market", "info"), h("strong", {}, String(s.steps.found ?? "News story").replace(/^News found: /, "")),
        h("small", {}, `Tracked: ${s.steps.tracked ?? "not recorded"} · AI: ${decision}`), h("small", { class: "news-wait" }, `Waiting for: ${s.waiting ?? "not recorded"}`));
    })) : activity == null ? stateMsg("unavailable", "News activity unavailable.") : stateMsg("empty", "No news activity recorded yet."));
}

async function refreshNews(force) {
  if (!newsBox || (!force && Date.now() - newsAt < NEWS_MS - 1000)) return;
  newsAt = Date.now();
  const get = async p => (await safeRead(p, { maxAge: 0 })).data ?? null;
  const [activity, risks] = await Promise.all([get("news/activity"), get("news/risks?state=open")]);
  paintNews(activity, risks);
}

onView("mission", root => {
  if (!newsBox || !root.contains(newsBox)) {
    newsBox = h("div", { class: "news-box" }, stateMsg("loading", "Loading news activity..."));
    root.append(panel("News activity", newsBox));
    newsAt = 0;
  }
  return refreshNews();
});
poll("mission:news", () => refreshNews(true), NEWS_MS, "mission");

// ---- Shortlist telemetry region (additive, self-contained). Own poll is the panel's, kept at POLL_MS so idle load is no faster than the cycle above. ----
let slRegion = null, slHandle = null;
const slInactive = t => (t?.pipeline?.window && t.pipeline.window !== "market" && t.pipeline.window !== "pre_market")
  ? "Monitoring inactive: market closed. Live market monitoring resumes at the next session." : "";
async function mountShortlist(root) {
  if (slRegion && root.contains(slRegion) && (slHandle || slRegion.dataset.state)) return;
  unmountShortlist(); // a rebuilt root must not leave the old panel's poller running
  slRegion = h("section", { class: "mission-shortlist", "aria-label": "Shortlist telemetry" });
  root.append(slRegion);
  slHandle = null; slRegion.dataset.state = "probing";
  const note = h("p", { class: "mission-note", "data-testid": "market-closed-note", hidden: true });
  const region = slRegion;
  try {
    const r = await fetch("/api/shortlist/telemetry", { cache: "no-store" });
    if (r.status === 404 || r.status === 405) { region.dataset.state = "unavailable"; region.replaceChildren(stateMsg("unavailable", "Shortlist service is not available in this build.")); return; }
  } catch { /* backend down: the panel shows its own banner */ }
  if (slRegion !== region || !root.contains(region)) return;
  const body = h("div", {});
  region.replaceChildren(note, body);
  const fetchJson = async (path, opts) => {
    const r = await fetch(path, { cache: "no-store", ...opts });
    if (!r.ok) throw new Error(`${path} ${r.status}`);
    const j = await r.json();
    if (path.endsWith("/telemetry")) { const m = slInactive(j); note.textContent = m; note.hidden = !m; }
    return j;
  };
  delete region.dataset.state;
  slHandle = mountShortlistPanel(body, { fetchJson, pollMs: POLL_MS });
}
function unmountShortlist() {
  slHandle?.destroy(); slHandle = null;
  slRegion?.remove(); slRegion = null;
}
onView("mission", root => mountShortlist(root));
const slLeave = () => setTimeout(() => { if (document.documentElement.dataset.nexusWorkspace !== "mission") unmountShortlist(); }, 0);
window.addEventListener("nexus:view", slLeave);
window.addEventListener("hashchange", slLeave);
