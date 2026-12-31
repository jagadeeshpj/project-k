import { mountShortlistPanel } from "/assets/ws/shortlist-panel.js";
import { h, onView, poll, safeRead, panel, table, metric, badge, stateMsg, fmtNum, fmtMoney, fmtPct, fmtUpdated, updatedTag, tone, selectSymbol } from "/assets/ws/ui.js";

// Home workspace (#home): unified command overview consolidating Mission Control.
// Strictly read-only except session controls (opening the Start Session drawer, Pause/Resume/Extend/Stop)
// and Start Research, reusing the exact existing POST endpoints and authorization checks.

const POLL_MS = 20000;
const IST = "Asia/Kolkata";
const int = (v) => (v == null || Number.isNaN(+v) ? "—" : (+v).toLocaleString("en-IN"));
const clock = (sec) => new Date(sec * 1000).toLocaleTimeString("en-IN", { hour12: false, timeZone: IST });
const pretty = (s) => String(s ?? "").replaceAll("_", " ");
const ACTION_KIND = { BUY: "pos", SELL: "neg", HOLD: "info", WAIT: "warn", REJECT: "neg" };
const SESSION_INPUTS = [
  "custom_minutes", "winddown_minutes", "capital_rupees", "max_daily_loss_rupees",
  "max_position_risk_rupees", "ai_calls", "ai_paid_usd", "ai_daily_usd", "ai_monthly_usd",
];
const SESSION_SELECTS = ["duration", "mode", "strategy", "end_policy", "intraday_entry_end", "intraday_square_off"];
const MANUAL_PERMS = ["manual_buy", "manual_sell"];

let ui = null;
let last = {};
let confirmStop = false;
let busy = false;
let drawer = null;
let drawerFields = null;

async function post(path, body) {
  const r = await fetch(`/api/${path}`, {
    method: "POST",
    cache: "no-store",
    ...(body !== undefined ? { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) } : {}),
  });
  let data = null;
  try { data = await r.json(); } catch { /* empty body */ }
  if (!r.ok) {
    const d = data?.detail;
    throw new Error(Array.isArray(d) ? d.map((e) => e.msg).join(". ") : typeof d === "string" ? d : `Request refused (${r.status})`);
  }
  return data;
}

function say(msg, bad = false) {
  if (!ui?.msg) return;
  ui.msg.className = `mission-msg ${bad ? "bad" : ""}`;
  ui.msg.textContent = msg;
}

async function act(label, fn) {
  if (busy) return;
  busy = true;
  confirmStop = false;
  paintActions();
  say(`${label}…`);
  try { say(await fn()); } catch (e) { say(e.message, true); }
  finally { busy = false; await refresh(true); }
}

const sessionState = () => last.ws?.session?.state ?? "IDLE";
const sessionLive = () => ["ACTIVE", "PAUSED", "WIND_DOWN"].includes(sessionState());

const sessionAction = (action, label, minutes) => act(label, async () => {
  await post(`sessions/${last.ws.session.id}/action`, { action, minutes: minutes ?? 30 });
  return `Session ${action} applied.`;
});

const startResearch = () => act("Starting research", async () => {
  const r = await post("research/sessions", {});
  return `Research started (${String(r.research_id).slice(0, 8)}).`;
});

function btn(label, onclick, { primary, danger, disabled, id, testid } = {}) {
  return h("button", {
    type: "button",
    id,
    dataset: testid ? { testid } : undefined,
    class: `ws-btn ${primary ? "primary" : ""} ${danger ? "danger" : ""}`,
    disabled: disabled || busy,
    onclick,
  }, label);
}

// ---- Start Session Drawer ----
function syncDrawerMode() {
  if (!drawerFields) return;
  drawerFields.customWrap.hidden = drawerFields.duration.value !== "custom";
  drawerFields.manualSet.hidden = drawerFields.mode.value !== "paper";
}

function buildSessionDrawer() {
  if (drawer) return drawer;
  const f = {};
  const field = (labelText, control, id) => h("label", { class: "hsd-field", id }, labelText, control);

  f.mode = h("select", { id: "hs-mode", onchange: syncDrawerMode },
    h("option", { value: "monitor" }, "Monitor only"),
    h("option", { value: "paper" }, "Autonomous paper"));
  f.duration = h("select", { id: "hs-duration", required: true, onchange: syncDrawerMode },
    [["", "Select duration…"], ["15", "15 minutes"], ["30", "30 minutes"], ["60", "1 hour"], ["120", "2 hours"],
      ["180", "3 hours"], ["custom", "Custom"], ["manual", "Until manually stopped"], ["market_close", "Until market close"]]
      .map(([v, l]) => h("option", { value: v }, l)));
  f.custom_minutes = h("input", { id: "hs-custom_minutes", type: "number", min: 15, max: 720, placeholder: "Server default" });
  f.customWrap = field("Custom minutes", f.custom_minutes, "hs-custom-wrap");
  f.winddown_minutes = h("input", { id: "hs-winddown_minutes", type: "number", min: 0, max: 30, required: true, placeholder: "Server default" });
  f.capital_rupees = h("input", { id: "hs-capital_rupees", type: "number", min: 100, placeholder: "Uncapped (uses available cash)" });
  f.walletCash = null;
  f.walletNote = h("span", { id: "hs-wallet-note", class: "hsd-note" }, "");
  f.fundWalletBtn = h("button", {
    type: "button",
    id: "hs-fund-wallet-btn",
    class: "ws-btn",
    hidden: true,
    onclick: async () => {
      const cap = Number(f.capital_rupees.value);
      if (!Number.isFinite(cap) || cap < 100) return;
      f.fundWalletBtn.disabled = true;
      f.msg.className = "hsd-msg";
      f.msg.textContent = "Updating paper wallet balance…";
      try {
        const res = await post("paper/capital", { cash_rupees: cap });
        f.walletCash = Number(res.cash);
        const msg = `Paper wallet set to ${fmtMoney(res.cash)} (PAPER ONLY).`;
        f.msg.textContent = msg;
        say(msg);
        syncWalletNote();
        await refresh(true);
      } catch (err) {
        f.msg.className = "hsd-msg bad";
        f.msg.textContent = err.message;
        say(err.message, true);
      } finally {
        f.fundWalletBtn.disabled = false;
      }
    },
  }, "Fund paper wallet to match cap (PAPER ONLY)");
  f.walletRow = h("div", { id: "hs-wallet-row", style: "display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-top:2px" },
    f.walletNote, f.fundWalletBtn);
  const syncWalletNote = () => {
    const wc = f.walletCash;
    const cap = f.capital_rupees.value === "" ? null : Number(f.capital_rupees.value);
    if (wc == null || !Number.isFinite(wc)) {
      f.walletNote.textContent = "";
      f.fundWalletBtn.hidden = true;
      return;
    }
    if (cap != null && Number.isFinite(cap) && cap > wc + 0.01) {
      f.walletNote.textContent = `Paper wallet cash is ${fmtMoney(wc)}. Capital cap only limits spend — it does not add wallet cash.`;
      f.fundWalletBtn.textContent = `Fund paper wallet to ${fmtMoney(cap)} (PAPER ONLY)`;
      f.fundWalletBtn.hidden = false;
    } else {
      f.walletNote.textContent = `Paper wallet cash: ${fmtMoney(wc)} (available for this session).`;
      f.fundWalletBtn.hidden = true;
    }
  };
  f.syncWalletNote = syncWalletNote;
  f.capital_rupees.addEventListener("input", syncWalletNote);
  f.max_daily_loss_rupees = h("input", { id: "hs-max_daily_loss_rupees", type: "number", min: 1, max: 2500, required: true, placeholder: "Server default" });
  f.strategy = h("select", { id: "hs-strategy" }, h("option", { value: "verified-momentum" }, "Verified momentum"));
  f.strategyNote = h("p", { id: "hs-strategy-note", class: "hsd-note" }, "");
  f.end_policy = h("select", { id: "hs-end_policy" },
    [["manual_review", "Require manual position review"], ["monitor", "Pause entries and retain monitoring"],
      ["retain_delivery", "Retain eligible delivery holdings"], ["close_intraday", "Close managed intraday positions"]]
      .map(([v, l]) => h("option", { value: v }, l)));
  f.manual_buy = h("input", { id: "hs-manual_buy", type: "checkbox" });
  f.manual_sell = h("input", { id: "hs-manual_sell", type: "checkbox" });
  f.manualSet = h("fieldset", { class: "hsd-fieldset", id: "hs-manual-permissions" },
    h("legend", {}, "Manual paper orders during this session"),
    h("label", { class: "hsd-check" }, f.manual_buy, "Allow paper buys"),
    h("label", { class: "hsd-check" }, f.manual_sell, "Allow sales from the manual paper ledger"));

  // Collapsed advanced limits & schedule (values populated from GET /api/sessions defaults)
  f.max_position_risk_rupees = h("input", { id: "hs-max_position_risk_rupees", type: "number", min: 1, max: 250, required: true, placeholder: "Server default" });
  f.ai_calls = h("input", { id: "hs-ai_calls", type: "number", min: 0, max: 5000, required: true, placeholder: "Server default" });
  f.ai_paid_usd = h("input", { id: "hs-ai_paid_usd", type: "number", min: 0, max: 50, step: ".0001", required: true, placeholder: "Server default" });
  f.ai_daily_usd = h("input", { id: "hs-ai_daily_usd", type: "number", min: 0, max: 100, step: ".0001", required: true, placeholder: "Server default" });
  f.ai_monthly_usd = h("input", { id: "hs-ai_monthly_usd", type: "number", min: 0, max: 500, step: ".0001", required: true, placeholder: "Server default" });
  f.symbols = h("input", { id: "hs-symbols", type: "text", placeholder: "INFY, RELIANCE, BSE:HDFCBANK" });
  f.intraday_entry_end = h("input", { id: "hs-intraday_entry_end", type: "time" });
  f.intraday_square_off = h("input", { id: "hs-intraday_square_off", type: "time" });
  f.msg = h("p", { id: "home-session-msg", class: "hsd-msg", role: "status", "aria-live": "polite" });
  f.submit = h("button", { type: "submit", class: "ws-btn primary", id: "home-session-submit" }, "Start trading session");
  f.advanced = h("details", { class: "drawer-advanced", id: "hs-advanced" },
    h("summary", {}, "Advanced limits & schedule"),
    h("div", { class: "hsd-grid" },
      field("Stop risk per position (INR)", f.max_position_risk_rupees),
      field("AI requests per session", f.ai_calls),
      field("Session AI cap (USD)", f.ai_paid_usd),
      field("Daily AI cap (USD)", f.ai_daily_usd),
      field("Monthly AI cap (USD)", f.ai_monthly_usd),
      field("Symbols (blank = all subscribed)", f.symbols),
      field("Earlier entry cutoff (IST)", f.intraday_entry_end),
      field("Earlier square-off (IST)", f.intraday_square_off)));

  const form = h("form", {
    class: "hsd-shell",
    onsubmit: async (e) => {
      e.preventDefault();
      if (busy) return;
      busy = true;
      f.submit.disabled = true;
      f.msg.className = "hsd-msg";
      f.msg.textContent = "Checking market data, ledger and AI providers…";
      const config = Object.fromEntries(SESSION_INPUTS.map((k) => [k, f[k].value === "" ? null : f[k].valueAsNumber]));
      for (const k of SESSION_SELECTS) config[k] = f[k].value || null;
      for (const k of MANUAL_PERMS) config[k] = config.mode === "paper" && f[k].checked;
      config.symbols = f.symbols.value.split(",").map((s) => s.trim().toUpperCase()).filter(Boolean);
      try {
        const res = await post("sessions", config);
        const okText = `Session authorized · ${String(res.id).slice(0, 8)} (${config.mode}).`;
        say(okText);
        f.msg.textContent = okText;
        drawer.close();
      } catch (err) {
        f.msg.className = "hsd-msg bad";
        f.msg.textContent = err.message;
        say(err.message, true);
      } finally {
        busy = false;
        f.submit.disabled = false;
        await refresh(true);
      }
    },
  },
    h("header", {},
      h("h2", { id: "hsd-title" }, "Start paper session ", badge("PAPER ONLY", "warn")),
      h("button", { type: "button", class: "ws-btn", "aria-label": "Close start session drawer", onclick: () => drawer.close() }, "Close")),
    h("div", { class: "hsd-body" },
      h("div", { class: "hsd-grid" },
        field("Mode", f.mode),
        field("Duration", f.duration),
        f.customWrap,
        field("Wind-down minutes", f.winddown_minutes),
        field("Capital cap (INR)", f.capital_rupees),
        field("Daily realized loss cap (INR)", f.max_daily_loss_rupees),
        field("Strategy", f.strategy),
        field("At session end", f.end_policy)),
      f.manualSet,
      f.walletRow,
      f.strategyNote,
      f.advanced,
      h("p", { class: "hsd-note" }, "Every session enforces existing backend authorization gates, capital/loss caps, and stops at verified market close. Real broker execution remains permanently locked."),
      f.msg),
    h("footer", { class: "hsd-foot" },
      h("button", { type: "button", class: "ws-btn", onclick: () => drawer.close() }, "Cancel"),
      f.submit));

  drawerFields = f;
  drawer = h("dialog", { id: "home-session-drawer", class: "home-session-drawer", "aria-labelledby": "hsd-title" }, form);
  drawer.addEventListener("close", () => { document.getElementById("m-start")?.focus({ preventScroll: true }); });
  document.body.append(drawer);
  syncDrawerMode();
  return drawer;
}

async function openSessionDrawer() {
  const dlg = buildSessionDrawer();
  drawerFields.msg.className = "hsd-msg";
  drawerFields.msg.textContent = "Loading session defaults…";
  if (!dlg.open) dlg.showModal();
  try {
    const [viewRes, stratRes, dashRes] = await Promise.allSettled([
      fetch("/api/sessions", { cache: "no-store" }).then((r) => r.json()),
      fetch("/api/strategies", { cache: "no-store" }).then((r) => (r.ok ? r.json() : null)),
      fetch("/api/dashboard", { cache: "no-store" }).then((r) => (r.ok ? r.json() : null)),
    ]);
    if (dashRes.status === "fulfilled" && dashRes.value?.cash != null) {
      drawerFields.walletCash = Number(dashRes.value.cash);
    }
    if (stratRes.status === "fulfilled" && stratRes.value?.strategies) {
      const raw = stratRes.value.strategies;
      const list = Array.isArray(raw) ? raw : Object.entries(raw || {}).map(([horizon, s]) => ({ horizon, ...s }));
      if (Array.isArray(raw)) {
        const enabled = list.filter((s) => s.enabled !== false && s.authorized !== false);
        if (enabled.length) {
          drawerFields.strategy.replaceChildren(...enabled.map((s) => h("option", { value: s.id }, s.name || s.id)));
        }
      } else {
        const authorized = list.filter((s) => s.authorized === true).map((s) => String(s.horizon || "").replaceAll("_", " "));
        drawerFields.strategyNote.textContent = authorized.length
          ? `Authorized horizons: ${authorized.join(", ")}.`
          : "No horizons authorized in Settings -> Strategies (session uses verified-momentum).";
      }
    }
    if (viewRes.status === "fulfilled" && (viewRes.value?.effective_defaults || viewRes.value?.defaults)) {
      const d = viewRes.value.effective_defaults || viewRes.value.defaults;
      if (Array.isArray(d.stale_defaults_reconciled) && d.stale_defaults_reconciled.length) {
        drawerFields.strategyNote.textContent = `${drawerFields.strategyNote.textContent ? drawerFields.strategyNote.textContent + " " : ""}Reconciled stale defaults: ${d.stale_defaults_reconciled.join(", ")}.`;
      }
      for (const k of [...SESSION_INPUTS, ...SESSION_SELECTS]) {
        if (!drawerFields[k]) continue;
        if (d[k] != null) drawerFields[k].value = d[k];
        else if (k === "capital_rupees") drawerFields[k].value = "";
      }
      for (const k of MANUAL_PERMS) drawerFields[k].checked = d[k] === true;
      drawerFields.symbols.value = Array.isArray(d.symbols) ? d.symbols.join(", ") : "";
      syncDrawerMode();
      drawerFields.syncWalletNote?.();
      drawerFields.msg.textContent = "";
    } else {
      drawerFields.msg.textContent = "Could not load server session defaults. Reload before starting a session.";
    }
  } catch {
    drawerFields.msg.textContent = "Could not load server session defaults. Reload before starting a session.";
  }
}

function paintActions() {
  const state = sessionState(), live = sessionLive();
  const stopping = confirmStop && live;
  const extendMins = h("input", {
    id: "m-extend-mins",
    type: "number",
    min: 1,
    max: 180,
    value: ui.extendMinutes ?? 30,
    "aria-label": "Extension minutes",
    disabled: !live || busy,
    onchange: (e) => { ui.extendMinutes = Math.max(1, Math.min(180, Number(e.target.value) || 30)); },
  });
  ui.actions.replaceChildren(
    btn("Start session", openSessionDrawer, { id: "m-start", testid: "home-start-session", primary: !live, disabled: live || state === "ENDING" }),
    state === "PAUSED"
      ? btn("Resume entries", () => sessionAction("resume", "Resuming entries"), { id: "m-resume" })
      : btn("Pause entries", () => sessionAction("pause", "Pausing entries"), { id: "m-pause", disabled: state !== "ACTIVE" }),
    h("span", { class: "home-extend-wrap" },
      extendMins,
      btn("Extend session", () => sessionAction("extend", "Extending session", ui.extendMinutes ?? 30), { id: "m-extend", disabled: !live })),
    stopping
      ? h("span", { class: "mission-confirm", role: "group", "aria-label": "Confirm stop" },
          "Stop the session?",
          btn("Confirm stop", () => sessionAction("end", "Stopping session"), { danger: true, id: "m-stop-yes" }),
          btn("Cancel", () => { confirmStop = false; paintActions(); }, { id: "m-stop-no" }))
      : btn("Stop session", () => { confirmStop = true; paintActions(); ui.actions.querySelector("#m-stop-no")?.focus(); }, { id: "m-stop", disabled: !live }),
    btn("Start research", startResearch, { id: "m-research" }),
  );
}

const tile = (label, value, note, kind) => {
  const el = metric(label, value, kind);
  el.append(h("small", {}, note || ""));
  return el;
};

// Strictly 6 KPI tiles
function paintMetrics() {
  if (!("dash" in last) && !("ws" in last)) return;
  const { dash, ws, dec } = last;
  const sess = ws?.session;
  const realized = dash ? (dash.today_realized_net_paise ?? dash.realized_net_paise) / 100 : null;
  const unreal = ws && ws.unrealized_paise != null ? ws.unrealized_paise / 100 : null;
  const pnl = realized == null ? null : realized + (unreal ?? 0);
  const today = new Date().toLocaleDateString("en-CA", { timeZone: IST });
  const todays = Array.isArray(dec) ? dec.filter((d) => new Date(d.created_at).toLocaleDateString("en-CA", { timeZone: IST }) === today).length : null;
  const agentsBusy = ws ? Object.values(ws.agents ?? {}).filter((a) => a.symbol).length : null;
  const jobs = last.research?.active_jobs?.filter((j) => j.state === "RUNNING").length ?? null;
  const tasks = agentsBusy == null && jobs == null ? null : (agentsBusy ?? 0) + (jobs ?? 0);
  const adm = last.eng?.admission ?? ws?.admission;
  const pacing = last.lc?.pacing;
  const fp = last.lc?.free_providers ?? last.eng?.free_providers_summary;
  const freeRem = fp?.total_remaining_quota ?? null;
  const freeAvail = fp?.eligible_count ?? null;
  const freeFailed = fp?.total_failed_today ?? 0;
  const queuedTotal = (fp?.queued_learning_jobs ?? 0) + (fp?.queued_review_jobs ?? 0);
  // Never show misleading "PACED" while verified free capacity remains available.
  const trulyExhausted = freeRem != null && freeRem <= 0 && freeAvail === 0;
  const paced = tasks === 0 && trulyExhausted;
  const aiLabel = tasks == null ? "—"
    : tasks > 0 ? `ACTIVE (${int(tasks)})`
    : trulyExhausted ? "QUOTA_WAIT"
    : paced ? "QUOTA_WAIT"
    : freeAvail != null && freeAvail > 0 ? `READY (${freeAvail} free)`
    : pretty(sess?.state ?? "IDLE");
  const aiNote = trulyExhausted
    ? (fp?.deferral_reason || adm?.reason || pacing?.reason || "All free providers exhausted")
    : freeAvail != null
      ? `${int(freeAvail)} free ready · ${int(freeRem)} calls left · ${int(freeFailed)} failed · ${int(queuedTotal)} queued`
      : `${int(agentsBusy)} specialists · ${int(jobs)} runs · ${int(todays)} decisions today`;
  const closedMkt = /CLOSED|CLOSING_END|WEEKEND|HOLIDAY|OVERNIGHT|AFTER_HOURS/i.test(String(dash?.market_session || ""));
  const mktLabel = closedMkt && dash?.quote_source === "STALE"
    ? "CLOSED (Last close)"
    : dash?.quote_source ? dash.quote_source : ws?.connection ? pretty(ws.connection) : "—";
  ui.metrics.replaceChildren(
    tile("Portfolio equity", dash ? fmtMoney(dash.equity) : "—", dash ? (dash.equity == null ? "Marks unavailable (stale/missing quotes)" : `${dash.quote_source} quotes`) : "Portfolio unavailable"),
    tile("Available cash", dash ? fmtMoney(dash.available_cash_paise / 100) : "—", dash ? `Total cash ${fmtMoney(dash.cash)}` : "Portfolio unavailable"),
    tile("Today's P&L", pnl == null ? "—" : fmtMoney(pnl), pnl == null ? "Portfolio unavailable" : `Realized ${fmtMoney(realized)} · unrealized ${unreal == null ? "unavailable" : fmtMoney(unreal)}`, tone(pnl)),
    tile("Open positions", dash ? int(dash.positions.length) : "—", dash ? `Protection managed: ${int(ws?.protection?.managed)}` : "Portfolio unavailable"),
    tile("AI research status", aiLabel, aiNote),
    tile("Market/data status", mktLabel,
      ws?.connection === "AUTH_FAILED"
        ? "Upstox OAuth expired (03:30 IST) · switch to Analytics token"
        : ws?.connection ? `Feed ${pretty(ws.connection)}${sess?.ends && sessionLive() ? ` · ends ${clock(sess.ends)} IST` : ""}` : "Feed status unavailable"),
  );
}

// Single-line horizontal pipeline: Universe > Eligible > Researched > Qualified > Blocked
function paintPipeline() {
  if (!("disc" in last) && !("ws" in last)) return;
  const { disc, ws, research } = last;
  const cov = disc?.coverage, st = ws?.report?.states, c = research?.counts;
  const hasRun = research?.run && c;
  const stages = [
    ["Universe", cov?.universe],
    ["Eligible", cov?.eligible],
    ["Researched", hasRun ? c.analysed : ws?.report?.ai_reviewed],
    ["Qualified", hasRun ? c.risk_approved : st?.VALIDATED ?? (ws?.report ? 0 : null)],
    ["Blocked", ws?.report ? (st?.REJECTED ?? 0) + (st?.EXPIRED ?? 0) : null],
  ];
  ui.pipeline.replaceChildren(...stages.flatMap(([name, value], i) => [
    i ? h("li", { class: "pipe-arrow", "aria-hidden": "true" }, ">") : null,
    h("li", { class: `pipe-stage ${name === "Blocked" ? "blocked" : ""}` },
      h("span", {}, name), h("strong", {}, int(value))),
  ].filter(Boolean)));
}

function paintMarketStatus() {
  const { dash, ws } = last;
  if (!ui.marketMeta) return;
  const breadth = dash?.breadth?.coverage
    ? `${dash.breadth.advancing} ↑ / ${dash.breadth.declining} ↓ / ${dash.breadth.unchanged} flat`
    : dash?.quote_source === "SIMULATED" ? "Fixture universe" : "No fresh breadth";
  const src = dash?.quote_source ?? "UNAVAILABLE";
  const upstox = ws?.upstox_state ?? dash?.upstox_state ?? "DISCONNECTED";
  ui.marketMeta.replaceChildren(
    h("span", {}, "Source: ", h("strong", {}, src)),
    h("span", {}, "Breadth: ", h("strong", {}, breadth)),
    h("span", {}, "Upstox: ", h("strong", {}, pretty(upstox))),
    updatedTag(Date.now(), { label: "Synced" }),
    h("a", { href: "#settings/market-data" }, "Market Data settings"),
  );
  if (dash?.indices) {
    for (const el of ui.marketBox.querySelectorAll("[data-index]")) {
      const tick = dash.indices[el.dataset.index];
      el.textContent = tick ? `${fmtNum(tick.price)}${tick.source === "STALE" ? " · stale" : ""}` : "—";
    }
  }
}

function eventKind(e) { return e.severity >= 3 ? "neg" : e.severity === 2 ? "warn" : "info"; }

function paintActivity() {
  if (!("ws" in last) && !("events" in last)) return;
  const { ws, research: rs, events } = last;
  if ("ws" in last) {
    const rows = [];
    if (ws) for (const [agent, a] of Object.entries(ws.agents ?? {})) if (a.symbol) {
      rows.push(h("li", {}, badge("AI", "info"), h("strong", {}, agent), ` analysing ${a.symbol}`,
        h("small", {}, a.elapsed != null ? ` ${a.elapsed}s` : "", a.route?.provider ? ` · ${a.route.provider}` : "")));
    }
    const jobs = rs?.active_jobs ?? [];
    const sel = rs?.run;
    for (const j of jobs) {
      const isSel = sel && j.id === sel.id, c = isSel ? rs.counts : null;
      const pct = c?.eligible ? Math.min(100, Math.round(((c.scanned || 0) / c.eligible) * 100)) : null;
      const stage = isSel ? (rs.current_task?.kind || rs.review_status) : j.task?.kind;
      rows.push(h("li", { class: "task" },
        j.state === "RUNNING" ? h("span", { class: "task-pulse", "aria-hidden": "true" }) : null,
        badge("RESEARCH", "info"), h("strong", {}, ` ${pretty(j.mode)} · ${pretty(j.state)}`), ` ${j.id.slice(0, 8)}`,
        h("div", { class: "prog" },
          h("span", {}, `Stage: ${stage || "waiting for the scheduler"}${rs?.current_task?.symbol && isSel ? ` (${rs.current_task.symbol})` : ""}`),
          pct == null ? h("small", {}, "Progress unavailable: eligible count not yet known")
            : h("span", { class: "bar" }, h("progress", { max: 100, value: pct, "aria-label": `Research progress ${pct}%` }), ` ${pct}% (${int(c.scanned)} / ${int(c.eligible)} scanned)`))));
    }
    ui.tasks.replaceChildren(rows.length ? h("ul", { class: "mission-list" }, rows)
      : stateMsg(ws || rs ? "empty" : "unavailable", ws || rs ? "No AI tasks running. Start research or a session to see live work here." : "Activity APIs are unavailable."));
  }
  if ("events" in last) {
    const list = events?.events ?? [];
    ui.feed.replaceChildren(events == null ? stateMsg("unavailable", "Activity events unavailable.")
      : list.length ? h("ul", { class: "mission-list feed" }, list.slice(0, 10).map((e) =>
          h("li", {}, h("time", { datetime: new Date(e.created).toISOString() }, clock(e.created / 1000)), badge(pretty(e.category), eventKind(e)), h("span", {}, e.message))))
        : stateMsg("empty", "No activity events recorded yet."));
  }
}

function reasonOf(d) {
  const rs = d.reports ?? [];
  const pick = d.action === "BUY" ? [...rs].sort((a, b) => b.score - a.score)[0]
    : rs.find((r) => r.verdict === "REJECT") ?? [...rs].sort((a, b) => b.score - a.score)[0];
  return pick ? `${pick.agent}: ${pick.rationale}` : "No specialist reports recorded.";
}

function paintBriefing() {
  if (!("dec" in last)) return;
  const { dec, ws } = last;
  if (dec == null) { ui.briefing.replaceChildren(stateMsg("unavailable", "Decision history unavailable.")); return; }
  const items = dec.map((d) => ({ t: Date.parse(d.created_at) / 1000, symbol: d.symbol, action: d.action, reason: reasonOf(d), score: d.score }));
  for (const o of ws?.opportunities ?? []) if (!o.decision_id && o.state === "REJECTED" && o.reason) {
    items.push({ t: o.completed ?? o.discovered, symbol: o.symbol, action: "REJECT", reason: o.reason });
  }
  items.sort((a, b) => b.t - a.t);
  ui.briefing.replaceChildren(items.length ? h("ul", { class: "mission-list briefing" }, items.slice(0, 8).map((i) =>
    h("li", {}, h("a", { href: "#activity", class: "brief-row", title: "Open in Activity" },
      h("strong", {}, i.symbol), badge(i.action, ACTION_KIND[i.action] ?? ""),
      i.t && Number.isFinite(i.t) ? h("time", { datetime: new Date(i.t * 1000).toISOString() }, `${clock(i.t)} IST`) : null,
      h("span", { class: "reason" }, i.reason)))))
    : stateMsg("empty", "No decisions recorded yet."));
}

function paintOpportunities() {
  if (!("opps" in last)) return;
  const { opps, scan, dash } = last;
  let rows = opps?.rows ?? [], src = "Independent rankings";
  if (!rows.length && Array.isArray(scan) && scan.length) {
    rows = scan.map((r) => ({ ...r, change: r.change_pct, technical: r.momentum_score, stage: "Scanner" }));
    src = `Scanner (${dash?.quote_source ?? "unknown"} quotes)`;
  }
  rows = rows.slice(0, 8);
  ui.radar.replaceChildren(opps == null && !rows.length ? stateMsg("unavailable", "Opportunity rankings unavailable.")
    : !rows.length ? stateMsg("empty", "No ranked opportunities yet. Discovery has not produced fresh candidates.")
      : table([
        { key: "symbol", label: "Symbol", render: (r) => h("a", { href: "#ai-research", onclick: () => selectSymbol(r.symbol) }, r.symbol) },
        { key: "name", label: "Name" },
        { key: "price", label: "Price", num: true, render: (r) => fmtNum(r.price) },
        { key: "change", label: "Chg", num: true, render: (r) => h("span", { class: tone(r.change) }, fmtPct(r.change)) },
        { key: "score", label: "Score", num: true, render: (r) => fmtNum(r.composite_score ?? r.technical, 1) },
        { key: "stage", label: "Stage", render: (r) => r.stage ?? "—" },
      ], rows, { caption: "AI-ranked opportunities" }));
  ui.radarSrc.textContent = `Source: ${src} · ${fmtUpdated(Date.now(), "Updated")}`;
}

function paintPositions() {
  if (!("dash" in last)) return;
  const { dash, ws } = last;
  if (!dash) { ui.positions.replaceChildren(stateMsg("unavailable", "Portfolio unavailable.")); return; }
  const rows = dash.positions.map((p) => ({
    ...p,
    pnl: p.mark == null ? null : (p.mark - p.average_price) * p.quantity,
    pct: p.mark == null ? null : (p.mark / p.average_price - 1) * 100,
  }));
  ui.positions.replaceChildren(
    rows.length ? table([
      { key: "symbol", label: "Symbol", render: (r) => h("a", { href: "#portfolio" }, r.symbol) },
      { key: "quantity", label: "Qty", num: true },
      { key: "average_price", label: "Avg", num: true, render: (r) => fmtNum(r.average_price) },
      { key: "mark", label: "Mark", num: true, render: (r) => (r.mark == null ? "— (no fresh quote)" : fmtNum(r.mark)) },
      { key: "pnl", label: "P&L", num: true, render: (r) => h("span", { class: tone(r.pnl) }, r.pnl == null ? "—" : `${fmtMoney(r.pnl)} (${fmtPct(r.pct)})`) },
    ], rows, { caption: "Open paper positions" }) : stateMsg("empty", "No open paper positions."),
    ...(ws?.protection ? [h("p", { class: "mission-note" }, `Protective exits managed: ${ws.protection.managed}, waiting for live quotes: ${ws.protection.waiting}.`)] : []),
  );
}

const PAINTERS = [paintMetrics, paintPipeline, paintMarketStatus, paintActivity, paintBriefing, paintOpportunities, paintPositions, paintActions, paintLearningBadge];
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

const TTL = {
  dashboard: POLL_MS - 500,
  "workstation/state": POLL_MS - 500,
  "workstation/events": 59000,
  "research/sessions": 59000,
  discovery: 59000,
  decisions: 59000,
  "opportunities?view=preliminary&limit=8": 59000,
  scanner: 59000,
  "learning/status": POLL_MS - 500,
  sessions: POLL_MS - 500,
};

async function refresh(force = false) {
  if (!ui) return;
  const get = async (key, p) => {
    const data = (await safeRead(p, { maxAge: force === true ? 0 : TTL[p] })).data ?? null;
    last = { ...last, [key]: data };
    if (key === "ws" && data?.research) last = { ...last, research: data.research };
    paintAll();
    return data;
  };
  const [, wsData, , , , opps] = await Promise.all([
    ["dash", "dashboard"], ["ws", "workstation/state"], ["events", "workstation/events"],
    ["disc", "discovery"], ["dec", "decisions"], ["opps", "opportunities?view=preliminary&limit=8"],
  ].map(([k, p]) => get(k, p)));
  await Promise.all([
    get("eng", "engine"),
    get("ready", "ai-router/readiness"),
    get("lc", "system/lifecycle"),
    get("learning", "learning/status"),
    get("sess", "sessions"),
  ]);
  if (!wsData?.research) await get("research", "research/sessions");
  if (!opps?.rows?.length) await get("scan", "scanner"); else last = { ...last, scan: null };
  paintAlertsBanner();
  paintAll();
  if (ui?.updated) {
    const now = Date.now();
    ui.updated.setAttribute("datetime", new Date(now).toISOString());
    ui.updated.title = `Last updated: ${new Date(now).toLocaleString("en-IN", { hour12: false, timeZone: IST })} IST`;
    ui.updated.textContent = fmtUpdated(now, "Updated");
  }
}

function paintLearningBadge() {
  if (!ui?.learningBadge) return;
  const s = last.learning;
  if (!s || typeof s !== "object" || !s.state) {
    ui.learningBadge.hidden = true;
    return;
  }
  const st = String(s.state).toUpperCase();
  let label = `Learning: ${pretty(st)}`;
  let kind = "info";
  if (st === "PAUSED") {
    label = "Learning: PAUSED";
    kind = "warn";
  } else if (st === "RUNNING") {
    label = "Learning: RUNNING";
    kind = "info";
  } else if (st === "WAITING_FOR_DATA") {
    const labeled = s.labeled_total ?? 0;
    const needed = s.min_total_signals ?? "—";
    label = `Learning: Waiting for data (${labeled}/${needed})`;
    kind = "warn";
  } else if (st === "IDLE") {
    const cyc = Number(s.advisory_cycles_today || 0);
    const val = Number((s.validated_lessons || 0) + (s.active_lessons || 0));
    const aiC = Number(s.ai_calls_today || 0);
    label = cyc > 0
      ? `Learning: IDLE (${cyc} cycle${cyc === 1 ? "" : "s"} · ${aiC} AI · ${val} lessons)`
      : "Learning: IDLE";
    kind = "pos";
  }
  const pending = Number(s.pending_approvals || 0);
  if (pending > 0) {
    label += ` · ${pending} pending approval(s)`;
  }
  const titleBase = s.state_reason
    ? `${s.state_reason} — zero authority over live trades; no profitability claimed`
    : "Offline learning layer — zero authority over live trades; no profitability claimed";
  ui.learningBadge.title = s.data_notice ? `${titleBase}. ${s.data_notice}` : titleBase;
  ui.learningBadge.replaceChildren(
    h("span", { class: `home-telemetry-pill ${kind}` }, label),
  );
  ui.learningBadge.hidden = false;
}

function paintAlertsBanner() {
  if (!ui?.alertBanner) return;
  const msgs = [];
  if (last.dash?.emergency_stop) msgs.push("Emergency stop is ACTIVE — new paper BUY entries are paused.");
  if (last.ws?.evidence_pause) msgs.push("Evidence pause active — automated entries halted pending fresh data.");
  const engState = last.eng?.state;
  const drainState = last.lc?.drain?.state || last.eng?.drain_state;
  if (drainState === "DRAINING" || drainState === "DRAINED") msgs.push(`System ${drainState} — new reviews and entries stopped; protection remains active.`);
  else if (engState === "CAP_REACHED" || last.eng?.cap_reached) msgs.push("CAP_REACHED — daily review/AI-call budget reached.");
  const us = last.ready?.unified_spend;
  const freeOnlyGlobal = (us && us.free_only_enforced !== false && !us.paid_active) || Boolean(last.ready?.split_key_routing?.free_only_enforced);
  const paidCapReached = !freeOnlyGlobal && Boolean(last.ready?.paid_cap_reached ?? last.ready?.paid_budget_locked);
  if (paidCapReached) msgs.push("BUDGET LOCKED — paid Gemini cap reached; falling back to free/deterministic.");
  if (last.ready?.shared_key_warning) msgs.push("SHARED KEY WARNING — paid and free Gemini keys appear identical.");
  if (last.sess?.config_drift?.stale) {
    const items = Array.isArray(last.sess.config_drift.drift_items) ? last.sess.config_drift.drift_items.join(", ") : "configuration changed";
    msgs.push(`Session config drift (${items}) — existing session preserved; start a new session to apply current Strategy Book.`);
  }
  if (ui.rcStatusStrip) {
    const parts = [];
    if (drainState === "DRAINING" || drainState === "DRAINED") parts.push(badge(drainState, "warn"));
    if (paidCapReached) parts.push(badge("BUDGET LOCKED", "warn"));
    if (last.ready?.shared_key_warning) parts.push(badge("SHARED KEY WARNING", "neg"));
    if (us) {
      const inr = Number(us.historical_paid_monthly_inr ?? us.paid_monthly_inr ?? 0);
      const usd = Number(us.usd || 0);
      const freeOnly = us.free_only_enforced !== false && !us.paid_active;
      const spendLabel = freeOnly
        ? `FREE_ONLY enforced · Today: $0.00 / ₹0.00 (Historical paid: ₹${inr.toFixed(2)} INR)`
        : (Number(us.paid_monthly_cap_inr || 0) > 0
            ? `Spend: $${usd.toFixed(2)} USD + ₹${inr.toFixed(2)} / ₹${Number(us.paid_monthly_cap_inr).toFixed(0)} INR (Paid Main Brain)`
            : `Spend: $${usd.toFixed(2)} USD + ₹${inr.toFixed(2)} INR (Paid Main Brain)`);
      parts.push(h("span", { class: `home-telemetry-pill ${freeOnly ? "pos" : "warn"}`, "data-testid": "home-unified-spend" }, spendLabel));
    }
    ui.rcStatusStrip.replaceChildren(...parts);
    ui.rcStatusStrip.hidden = !parts.length;
  }
  ui.alertBanner.hidden = !msgs.length;
  ui.alertBanner.textContent = msgs.join(" ");
}

function build(root) {
  const indexRow = h("div", { class: "home-indices" },
    ["NIFTY 50", "SENSEX", "BANK NIFTY", "INDIA VIX"].map((idx) =>
      h("span", {}, idx, " ", h("b", { dataset: { index: idx } }, "—"))));
  ui = {
    extendMinutes: 30,
    msg: h("p", { class: "mission-msg", role: "status", "aria-live": "polite" }),
    actions: h("div", { class: "mission-actions home-actions", role: "group", "aria-label": "Session and research controls" }),
    metrics: h("div", { class: "ws-metrics home-metrics" }),
    pipeline: h("ol", { class: "home-pipeline mission-pipeline", "aria-label": "Discovery pipeline" }),
    marketMeta: h("div", { class: "home-market-meta" }),
    marketBox: h("div", { class: "home-market-strip" }, indexRow),
    briefing: h("div", {}, stateMsg("loading", "Loading AI summaries...")),
    tasks: h("div", {}, stateMsg("loading", "Loading AI engine activity...")),
    feed: h("div", {}, stateMsg("loading", "Loading events...")),
    radar: h("div", {}, stateMsg("loading", "Loading ranked opportunities...")),
    positions: h("div", {}, stateMsg("loading", "Loading open paper positions...")),
    radarSrc: h("small", { class: "mission-note" }),
    updated: updatedTag(null, { label: "Updated", testid: "home-last-updated" }),
    learningBadge: h("a", {
      href: "#activity/learning",
      dataset: { testid: "learning-status-badge" },
      title: "Offline learning layer — zero authority over live trades; no profitability claimed",
      style: "text-decoration:none",
      hidden: true,
    }),
    alertBanner: h("div", { class: "home-alert-banner", role: "alert", hidden: true }),
    rcStatusStrip: h("div", { class: "home-telemetry-grid", dataset: { testid: "home-rc-status-banner" }, hidden: true }),
    newsBox: h("div", { class: "news-box" }, stateMsg("loading", "Loading critical alerts & blockers...")),
    systemDetails: h("details", { id: "home-system-details", class: "home-system-details" },
      h("summary", {}, "System Details · Scanner telemetry, API/AI usage, freshness & diagnostics")),
  };
  ui.marketBox.append(ui.marketMeta);

  const monitorLink = h("a", {
    id: "home-open-monitor",
    class: "ws-btn home-monitor-link",
    href: "/?compact=1#monitor",
    target: "nexus-monitor",
    title: "Open compact monitoring window",
    onclick: (event) => {
      const opened = window.open(event.currentTarget.href, "nexus-monitor", "popup,width=490,height=690");
      if (opened) { event.preventDefault(); opened.opener = null; }
    },
  }, "Compact monitor ↗");

  root.replaceChildren(
    h("header", { class: "home-head" }, ui.actions, h("div", { class: "home-actions" }, ui.learningBadge, ui.updated, monitorLink)),
    ui.alertBanner,
    ui.rcStatusStrip,
    ui.msg,
    ui.metrics,
    h("div", { class: "home-pipeline-bar" },
      h("span", { class: "home-pipeline-label" }, "Discovery pipeline"),
      ui.pipeline),
    panel("Market status & data availability", ui.marketBox),
    h("div", { class: "ws-grid mission-cols" },
      panel("AI-ranked opportunities", h("div", {}, ui.radar, ui.radarSrc), { actions: [h("a", { href: "#discover" }, "Open Discover")] }),
      panel("Latest AI-generated opportunity summaries", ui.briefing, { actions: [h("a", { href: "#activity" }, "All activity")] })),
    h("div", { class: "ws-grid mission-cols" },
      panel("Open paper position summary", ui.positions, { actions: [h("a", { href: "#portfolio" }, "Open Portfolio")] }),
      panel("AI engine activity", h("div", {}, ui.tasks, h("h3", { class: "mission-sub" }, "Recent events"), ui.feed))),
    panel("Critical alerts & blockers", h("div", {}, ui.alertBanner, ui.newsBox), { actions: [h("a", { href: "#decisions/holds" }, "Holds & blocks")] }),
    ui.systemDetails,
  );
  paintActions();
  ui.metrics.replaceChildren(...["Portfolio equity", "Available cash", "Today's P&L", "Open positions", "AI research status", "Market/data status"].map((l) => tile(l, "—", "Loading…")));
  ui.pipeline.replaceChildren(...["Universe", "Eligible", "Researched", "Qualified", "Blocked"].flatMap((n, i) => [
    i ? h("li", { class: "pipe-arrow", "aria-hidden": "true" }, ">") : null,
    h("li", { class: `pipe-stage ${n === "Blocked" ? "blocked" : ""}` }, h("span", {}, n), h("strong", {}, "—")),
  ].filter(Boolean)));
}

onView("home", (root) => {
  if (!ui || !root.contains(ui.actions)) build(root);
  return refresh();
});
poll("home", () => refresh(), POLL_MS, "home");

// ---- Critical alerts & open news risks (independent 30s cycle) ----
const NEWS_MS = 30000;
const TIER = { CONFIRMED_CRITICAL: "Confirmed critical", SERIOUS_UNVERIFIED: "Serious, unverified", ORDINARY_UNVERIFIED: "Ordinary, unverified", MONITORING: "Monitoring" };
let newsAt = 0;

function paintNews(activity, risks) {
  if (!ui?.newsBox) return;
  if (activity == null && risks == null) {
    ui.newsBox.replaceChildren(stateMsg("unavailable", "Critical alerts & news risks unavailable."));
    return;
  }
  const stories = new Map();
  const seenTitles = new Set();
  for (const e of activity?.events ?? []) {
    if (String(e.step).startsWith("review:")) continue;
    const key = `${e.story_id}:${e.symbol}`;
    const s = stories.get(key) ?? { symbol: e.symbol, waiting: e.waiting_for, steps: {} };
    s.steps[e.step] ??= e.message;
    stories.set(key, s);
  }
  const open = (risks?.risks ?? []).filter((r) => r.tier !== "CLEARED");
  const byTier = Object.entries(TIER).map(([t, label]) => [label, open.filter((r) => r.tier === t).length]);
  const rows = [];
  for (const s of stories.values()) {
    const titleKey = String(s.steps.found ?? "").replace(/^News found:\s*/i, "").trim().toLowerCase();
    if (titleKey && seenTitles.has(`${s.symbol}:${titleKey}`)) continue;
    if (titleKey) seenTitles.add(`${s.symbol}:${titleKey}`);
    rows.push(s);
    if (rows.length >= 6) break;
  }
  ui.newsBox.replaceChildren(
    risks == null ? stateMsg("unavailable", "News risks unavailable.")
      : h("p", { class: "mission-note news-tiers" }, "Open news risks: ", byTier.map(([l, n]) => `${l} ${n}`).join(" · "), ` · ${fmtUpdated(newsAt || Date.now(), "Checked")}`),
    rows.length ? h("ul", { class: "mission-list news-list" }, rows.map((s) => {
      const decision = s.steps.risk ?? s.steps.reeval ?? s.steps.research ?? "No AI decision yet";
      return h("li", {}, badge(s.symbol || "market", "info"),
        h("strong", {}, String(s.steps.found ?? "News story").replace(/^News found: /, "")),
        h("small", {}, `Tracked: ${s.steps.tracked ?? "not recorded"} · AI: ${decision}`),
        h("small", { class: "news-wait" }, `Waiting for: ${s.waiting ?? "not recorded"}`));
    })) : activity == null ? stateMsg("unavailable", "News activity unavailable.") : stateMsg("empty", "No critical alerts or news risks recorded yet."),
  );
}

async function refreshNews(force) {
  if (!ui?.newsBox || (!force && Date.now() - newsAt < NEWS_MS - 1000)) return;
  newsAt = Date.now();
  const get = async (p) => (await safeRead(p, { maxAge: 0 })).data ?? null;
  const [activity, risks] = await Promise.all([get("news/activity"), get("news/risks?state=open")]);
  paintNews(activity, risks);
}

onView("home", () => {
  newsAt = 0;
  return refreshNews(true);
});
poll("home:news", () => refreshNews(true), NEWS_MS, "home");

// ---- Collapsed System Details: research health + shortlist telemetry mount here so Home stays calm ----
let slRegion = null, slHandle = null, rhRegion = null;
const slInactive = (t) => (t?.pipeline?.window && t.pipeline.window !== "market" && t.pipeline.window !== "pre_market")
  ? "Live market monitoring paused (market closed); overnight/pre-market shortlist checks may still run." : "";

async function paintResearchHealth() {
  const host = ui?.systemDetails;
  if (!host) return;
  if (!rhRegion || !host.contains(rhRegion)) {
    rhRegion = h("section", { class: "home-research-health home-system-body", "data-testid": "home-research-health", "aria-label": "AI research health and quota" });
    host.append(rhRegion);
  }
  const region = rhRegion;
  try {
    const [mr, rr, fpr, hyr] = await Promise.all([
      fetch("/api/metrics/research", { cache: "no-store" }),
      fetch("/api/ai-router/readiness", { cache: "no-store" }),
      fetch("/api/fast-path", { cache: "no-store" }).catch(() => null),
      fetch("/api/hybrid/status", { cache: "no-store" }).catch(() => null),
    ]);
    if (!mr.ok || !rr.ok) {
      region.replaceChildren(h("p", { class: "mission-note" }, "Research health metrics unavailable."));
      return;
    }
    const m = await mr.json();
    const r = await rr.json();
    const fp = fpr && fpr.ok ? await fpr.json() : null;
    const hy = hyr && hyr.ok ? await hyr.json() : null;
    if (rhRegion !== region || !host.contains(region)) return;
    const blocked = Array.isArray(r.agents_blocked) ? r.agents_blocked : [];
    const noComplex = blocked.some((b) => String(b?.reason || "").toLowerCase().includes("no complex route") || b?.agent === "Critical Review" || b?.agent === "Fundamental Research");
    const wastedEntries = Object.entries(m.wasted_calls_today || {}).sort((a, b) => (b[1]?.wasted || 0) - (a[1]?.wasted || 0));
    const wastedText = wastedEntries.length
      ? wastedEntries.map(([p, s]) => `${p}: ${s.wasted}/${s.total} wasted`).join(" · ")
      : "none today";
    const rawSpend = r.ai_spend_usd ?? m.ai_spend_usd;
    const spendText = rawSpend != null && Number.isFinite(Number(rawSpend)) ? `$${Number(rawSpend).toFixed(2)}` : "—";
    const rows = [
      h("p", { class: "mission-note" },
        `5/5 completion rate: ${m.all_five_completion_rate_pct ?? 0}% (${m.all_five_complete ?? 0}/${m.total_decisions ?? 0}) · ` +
        `Complete reviews remaining today (estimate): ${m.complete_reviews_remaining_today ?? 0} · ` +
        `Eligible models: ${r.eligible_models ?? 0}/${r.registered_models ?? 0}`),
      h("p", { class: "mission-note" }, `Wasted AI calls today: ${wastedText} · AI spend: ${spendText}`),
    ];
    const newsApp = r.news_approvability ?? m.news_approvability;
    if (newsApp && typeof newsApp === "object") {
      const ok = Boolean(newsApp.approvals_possible ?? newsApp.approvable ?? newsApp.ok ?? newsApp.allowed);
      const firstReason = Array.isArray(newsApp.reasons) && newsApp.reasons.length
        ? String(newsApp.reasons[0])
        : (newsApp.reason ? String(newsApp.reason) : "");
      rows.push(h("div", { class: "home-telemetry-grid", "data-testid": "home-news-approvability" },
        h("span", { class: `home-telemetry-pill ${ok ? "pos" : "warn"}` },
          `News approvable: ${ok ? "Yes" : "No"}${firstReason ? ` (${firstReason})` : ""}`)));
    }
    if (fp || hy) {
      const su = fp?.latency?.state_update;
      const latTxt = su?.n ? `state p50=${su.p50_us}µs p95=${su.p95_us}µs` : "waiting ticks";
      const alertCount = Array.isArray(fp?.protection_alerts) ? fp.protection_alerts.length : 0;
      const modeTone = (hy?.ai_execution_mode || "HYBRID") === "DETERMINISTIC" ? "info" : "pos";
      rows.push(h("div", { class: "home-telemetry-grid", "data-testid": "home-fast-path-telemetry" },
        h("span", { class: `home-telemetry-pill ${modeTone}` }, `Mode: ${hy?.ai_execution_mode || "HYBRID"}`),
        h("span", { class: "home-telemetry-pill" }, `Ticks: ${fp?.tick_events ?? 0}`),
        h("span", { class: "home-telemetry-pill" }, `Closed bars: ${fp?.bar_events ?? 0}`),
        h("span", { class: "home-telemetry-pill info" }, latTxt),
        h("span", { class: "home-telemetry-pill" }, `Cache hit: ${fp?.cache?.hit_rate_pct ?? 0}%`),
        h("span", { class: `home-telemetry-pill ${alertCount ? "warn" : ""}` }, `Protection alerts: ${alertCount}`)));
    }
    const sk = hy?.split_key_routing || r?.split_key_routing;
    if (sk) {
      const mbLabel = sk.free_only_enforced
        ? "Free Only (Paid Blocked)"
        : (sk.main_brain_tier === "paid_tier_1" ? "Paid Tier 1"
            : sk.main_brain_tier === "free" ? "Free Tier" : "Deterministic");
      const spLabel = sk.specialists_tier === "free_tier" ? "Free Tier"
        : sk.specialists_tier === "paid_allowed" ? "Paid Allowed" : "Deterministic";
      const pills = [
        h("span", { class: "home-telemetry-pill info" }, `Main Brain: ${mbLabel}`),
        h("span", { class: "home-telemetry-pill pos" }, `Specialists: ${spLabel}`),
        h("span", { class: "home-telemetry-pill" },
          sk.free_only_enforced
            ? `Historical paid spend: ₹${Number(sk.historical_paid_daily_inr ?? sk.paid_daily_inr ?? 0).toFixed(2)} daily · ₹${Number(sk.historical_paid_monthly_inr ?? sk.paid_monthly_inr ?? 0).toFixed(2)} monthly (locked)`
            : `Paid spend: ₹${Number(sk.paid_daily_inr || 0).toFixed(2)}/₹${sk.paid_daily_cap_inr ?? 45} daily · ₹${Number(sk.paid_monthly_inr || 0).toFixed(2)}/₹${sk.paid_monthly_cap_inr ?? 800} monthly`),
      ];
      if (sk.paid_budget_locked && !sk.free_only_enforced) pills.push(h("span", { class: "home-telemetry-pill warn" }, "BUDGET LOCKED"));
      if (sk.shared_key_warning) pills.push(h("span", { class: "home-telemetry-pill neg" }, "SHARED KEY WARNING"));
      if (hy?.nse_mcp) {
        const nm = hy.nse_mcp;
        const nmTxt = nm.calls
          ? `NSE MCP: ${nm.calls} calls · ${nm.cache_hits ?? 0} cached · p50=${nm.p50_ms ?? 0}ms`
          : "NSE MCP: ready";
        pills.push(h("span", { class: "home-telemetry-pill info", "data-testid": "home-nse-mcp-pill" }, nmTxt));
        pills.push(h("button", {
          type: "button",
          class: "home-telemetry-pill",
          "data-testid": "home-nse-mcp-sync",
          onclick: async (e) => {
            const b = e.currentTarget;
            b.disabled = true;
            b.textContent = "Syncing NSE MCP…";
            try {
              const r = await fetch("/api/nse-mcp/sync-fast-path?limit=500", { method: "POST" });
              if (!r.ok) throw new Error(`HTTP ${r.status}`);
              const j = await r.json();
              b.textContent = `Synced ${j.ingested ?? 0} (Delayed)`;
              setTimeout(() => paintResearchHealth(), 300);
            } catch {
              b.textContent = "Sync unavailable";
              b.disabled = false;
            }
          },
        }, "Sync NSE MCP"));
      }
      rows.push(h("div", { class: "home-telemetry-grid", "data-testid": "home-split-key-routing" }, ...pills));
    }
    rows.push(h("p", { class: "mission-note" }, updatedTag(Date.now(), { label: "Updated" })));
    if (noComplex) {
      rows.unshift(h("p", { class: "mission-note", "data-testid": "no-complex-route-warning" },
        "No complex route available: Fundamental Research / Critical Review cannot fall back to non-complex models without approval."));
    } else if (blocked.length) {
      rows.unshift(h("p", { class: "mission-note" },
        `Blocked specialists: ${blocked.map((b) => b.agent).join(", ")}`));
    }
    region.replaceChildren(h("h4", {}, "AI Research Health & Quota"), ...rows);
  } catch {
    if (rhRegion === region && host.contains(region)) {
      region.replaceChildren(h("p", { class: "mission-note" }, "Research health metrics unavailable."));
    }
  }
}

async function mountShortlist() {
  const host = ui?.systemDetails;
  if (!host) return;
  paintResearchHealth();
  if (slRegion && host.contains(slRegion) && (slHandle || slRegion.dataset.state)) return;
  unmountShortlist();
  slRegion = h("section", { class: "mission-shortlist home-system-body", "aria-label": "Shortlist telemetry" });
  host.append(slRegion);
  slHandle = null;
  slRegion.dataset.state = "probing";
  const note = h("p", { class: "mission-note", "data-testid": "market-closed-note", hidden: true });
  const region = slRegion;
  let initialTelemetry = null;
  try {
    const r = await fetch("/api/shortlist/telemetry", { cache: "no-store" });
    if (r.status === 404 || r.status === 405) {
      region.dataset.state = "unavailable";
      region.replaceChildren(stateMsg("unavailable", "Shortlist service is not available in this build."));
      return;
    }
    if (r.ok) {
      initialTelemetry = await r.json();
      const m = slInactive(initialTelemetry);
      note.textContent = m;
      note.hidden = !m;
    }
  } catch { /* backend down: panel shows its own banner */ }
  if (slRegion !== region || !host.contains(region)) return;
  const body = h("div", {});
  region.replaceChildren(note, body);
  const fetchJson = async (path, opts) => {
    const r = await fetch(path, { cache: "no-store", ...opts });
    if (!r.ok) throw new Error(`${path} ${r.status}`);
    const j = await r.json();
    if (path.endsWith("/telemetry")) {
      const m = slInactive(j);
      note.textContent = m;
      note.hidden = !m;
    }
    return j;
  };
  delete region.dataset.state;
  slHandle = mountShortlistPanel(body, { fetchJson, pollMs: POLL_MS, initialTelemetry });
}

function unmountShortlist() {
  slHandle?.destroy();
  slHandle = null;
  slRegion?.remove();
  slRegion = null;
}

onView("home", () => mountShortlist());
const slLeave = () => setTimeout(() => { if (document.documentElement.dataset.nexusWorkspace !== "home") unmountShortlist(); }, 0);
window.addEventListener("nexus:view", slLeave);
window.addEventListener("hashchange", slLeave);
