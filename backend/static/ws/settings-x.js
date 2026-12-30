// Settings presentation only: shows an unsaved-changes badge. Save/dirty logic stays in terminal.js (the apply button's disabled state is its dirty flag).
const save = document.getElementById("apply-settings");
const bar = save?.closest(".settings-actions");
if (save && bar) {
  const badge = document.createElement("span");
  badge.className = "settings-dirty";
  badge.setAttribute("role", "status");
  const sync = () => { badge.textContent = save.disabled ? "" : "Unsaved changes"; bar.classList.toggle("is-dirty", !save.disabled); };
  bar.prepend(badge);
  new MutationObserver(sync).observe(save, { attributes: true, attributeFilter: ["disabled"] });
  sync();
}

// Intelligence sources (news). Backend owns all state/validation: this only shows what it returns and relays user actions.
import { NexusStore } from "/assets/nexus-store.js";
import { h, badge, stateMsg } from "/assets/ws/ui.js";

// Exchange focus selector lives strictly in the global header (#exchange-switch).
// UDiFF NSE/BSE archive import control in Settings > Market Data (reuses existing POST /api/research/exchange-archive).
{
  const upstoxSec = document.querySelector('section[data-views="upstox"]');
  if (upstoxSec && !upstoxSec.querySelector("#settings-udiff-form")) {
    const exSel = h("select", { name: "exchange", "aria-label": "Exchange" }, h("option", {}, "NSE"), h("option", {}, "BSE"));
    const fileIn = h("input", { type: "file", name: "report", accept: ".csv,.zip", required: true });
    const msg = h("span", { class: "news-msg", role: "status" });
    const form = h("form", {
      id: "settings-udiff-form",
      class: "backtest-form",
      onsubmit: async (e) => {
        e.preventDefault();
        const report = fileIn.files[0];
        if (!report) return;
        if (!await window.nexusConfirm("Import exchange report", `Import ${report.name} into ${exSel.value} history?`)) return;
        msg.textContent = "Importing…";
        try {
          const r = await fetch(`/api/research/exchange-archive?exchange=${encodeURIComponent(exSel.value)}`, { method: "POST", body: report, cache: "no-store" });
          const j = await r.json().catch(() => ({}));
          if (!r.ok) throw new Error(typeof j.detail === "string" ? j.detail : "Import rejected");
          msg.textContent = `${j.date} · ${j.instruments} listings · ${j.duplicate ? "Already imported" : "Imported"}`;
        } catch (err) { msg.textContent = err.message; }
      },
    }, h("label", {}, "Exchange", exSel), h("label", {}, "UDiFF cash-equity CSV/ZIP", fileIn), h("button", { type: "submit", class: "primary" }, "Import archive"), msg);
    upstoxSec.append(h("details", { class: "coverage-note" }, h("summary", {}, "UDiFF NSE/BSE archive import"), form));
  }
}

const newsHost = h("section", { class: "news-sources", "aria-labelledby": "news-sources-h" });
document.querySelector('section[data-views="settings"]')?.append(newsHost);
const when = (t) => (t ? `${new Date(t * 1000).toLocaleString("en-IN", { timeZone: "Asia/Kolkata", hour12: false })} IST` : "never");
const age = (t) => { if (!t) return "no items seen"; const d = (Date.now() / 1000 - t) / 86400; return d < 1 ? "under 1 day old" : `${Math.floor(d)} day(s) old`; };
const detail = (j) => (typeof j?.detail === "string" ? j.detail : "Request refused");

async function call(method, path, body) {
  const res = await fetch(`/api/news/sources${path}`, { method, cache: "no-store", headers: { "Content-Type": "application/json" }, body: body && JSON.stringify(body) });
  const json = await res.json().catch(() => null);
  if (!res.ok) throw new Error(detail(json));
  return json;
}

function statusBadge(s) {
  if (s.status === "VERIFIED") return badge("VERIFIED", "pos");
  if (s.status.startsWith("FAILED")) return badge(s.status.replace(":", " - "), "neg");
  return badge("UNVERIFIED - not fetched", "warn");
}

function row(s) {
  const msg = h("span", { class: "news-msg", role: "status" });
  const url = h("input", { type: "url", value: s.url, "aria-label": `${s.label} feed URL`, maxlength: 300, class: "news-url" });
  const run = (fn) => async () => {
    msg.textContent = "Working...";
    try { const next = await fn(); msg.textContent = ""; row.replaceWith(row = build(next)); }
    catch (e) { msg.textContent = e.message; }
  };
  const build = (v) => row_(v, url, msg, run);
  let row = build(s);
  return row;
}

function row_(s, url, msg, run) {
  const verify = s.verify_report;
  return h("div", { class: "news-row", dataset: { source: s.key } },
    h("div", { class: "news-head" }, h("strong", {}, s.label), badge(s.source_class), statusBadge(s),
      s.url_is_candidate && (!s.status || s.status === "UNVERIFIED") ? badge("candidate URL, unchecked") : null),
    h("div", { class: "news-line" }, url,
      h("button", { type: "button", onclick: run(() => call("PUT", `/${s.key}`, { enabled: s.enabled, url: url.value.trim() })) }, "Save URL"),
      h("label", {}, h("input", { type: "checkbox", checked: s.enabled, onchange: (e) => run(() => call("PUT", `/${s.key}`, { enabled: e.target.checked }))() }), " Enabled"),
      h("button", { type: "button", class: "news-check", onclick: run(() => call("POST", `/${s.key}/verify`).then(() => call("GET", "").then((r) => r.sources.find((x) => x.key === s.key)))) }, "Check source")),
    h("div", { class: "news-meta" },
      h("span", {}, `Last OK fetch: ${when(s.last_ok_at)}`), h("span", {}, `Newest item: ${age(s.newest_item_at)}`),
      s.last_error ? h("span", { class: "news-err" }, `Last error: ${s.last_error}`) : null,
      verify?.status && verify.status !== "VERIFIED"
        ? h("span", { class: "news-err" }, `Verification: ${verify.status}${verify.http_status != null ? ` (HTTP ${verify.http_status})` : ""}`)
        : null, msg));
}

async function load() {
  if (location.hash.split("/")[0] !== "#settings") return;
  try {
    const { sources } = await call("GET", "");
    newsHost.replaceChildren(h("h3", { id: "news-sources-h" }, "Intelligence sources"),
      h("p", { class: "news-note" }, "Feeds marked UNVERIFIED stay off until checked. Verified feeds poll automatically when enabled; press Check source to re-verify any URL."), ...sources.map(row));
  } catch (e) { newsHost.replaceChildren(h("h3", { id: "news-sources-h" }, "Intelligence sources"), stateMsg("error", `Sources unavailable: ${e.message}`)); }
}
window.addEventListener("nexus:view", load);
window.addEventListener("hashchange", load);
load();

// Main Brain dynamic strategy controller. Recommends dynamic risk budgets & configs; never silently authorizes strategies.
const mbHost = h("section", { class: "strat-sources main-brain-book", "aria-labelledby": "main-brain-h" });
const tradingRiskSec = document.querySelector('section[data-views="risk"]') || document.querySelector('section[data-views="settings"]');
tradingRiskSec?.append(mbHost);

const fmtRs = (v) => (v == null || Number.isNaN(Number(v)) ? "--" : `₹${Number(v).toLocaleString("en-IN", { maximumFractionDigits: 2 })}`);
const fmtTs = (ts) => (ts ? new Date(Number(ts) * 1000).toLocaleString("en-IN", { timeZone: "Asia/Kolkata" }) : "never");

async function loadMainBrain() {
  if (location.hash.split("/")[0] !== "#settings") return;
  const head = h("h3", { id: "main-brain-h" }, "Main Brain Dynamic Strategy Controller");
  let st;
  try {
    const res = await fetch("/api/main-brain/state", { cache: "no-store" });
    if (!res.ok) throw new Error(detail(await res.json().catch(() => null)));
    st = await res.json();
  } catch (e) { mbHost.replaceChildren(head, stateMsg("error", `Main Brain unavailable: ${e.message}`)); return; }

  const msg = h("span", { class: "strat-msg", role: "status" });
  const isManaged = st.control?.mode === "main_brain_managed";
  const budget = st.shared_risk_budget || {};
  const cal = st.confidence_calibration || {};
  const corr = st.correlation_report || {};
  const bCalc = st.budget_calculations || {};
  const cBreak = st.calculation_breakdown || {};
  const inp = st.inputs_summary || {};
  const pending = st.pending_approval;
  const displayNames = st.display_names || STRAT_DISPLAY;

  const act = async (url, opts, label) => {
    msg.textContent = `${label}...`;
    try {
      const res = await fetch(url, { cache: "no-store", ...opts });
      if (!res.ok) throw new Error(detail(await res.json().catch(() => null)));
      await Promise.all([loadMainBrain(), loadStrategies()]);
    } catch (e) { msg.textContent = e.message; }
  };

  const calBadgeTone = cal.calibration_status === "DEGRADED_NEGATIVE_EDGE" || cal.calibration_status === "STALE_EVIDENCE" ? "neg" : (cal.calibration_status === "INSUFFICIENT_SAMPLE" ? "warn" : "pos");
  const controlsRow = h("div", { class: "strat-row" },
    h("div", { class: "strat-head" },
      badge(isManaged ? "MAIN BRAIN MANAGED" : "MANUAL OVERRIDE", isManaged ? "pos" : "warn"),
      badge(`Calibrated Confidence ${Math.round((st.confidence || 0) * 100)}% (${cal.calibration_status || "PRIOR"}, n=${cal.sample_size ?? 0})`, calBadgeTone),
      h("span", { class: "news-meta" }, `Last updated: ${fmtTs(st.last_updated)} IST`),
      h("button", { type: "button", class: "mb-refresh", onclick: () => act("/api/main-brain/recommend", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" }, "Refreshing") }, "Refresh Recommendation"),
      isManaged
        ? h("button", { type: "button", class: "mb-override", onclick: () => act("/api/main-brain/mode", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ mode: "manual_override", reason: "ui_manual_override" }) }, "Switching to manual") }, "Manual Override")
        : h("button", { type: "button", class: "mb-restore", onclick: () => act("/api/main-brain/restore", { method: "POST" }, "Restoring Main Brain") }, "Restore to Main Brain"),
      msg));

  const budgetRow = h("div", { class: "strat-row mb-budget" },
    h("div", { class: "strat-line" },
      h("span", { class: "mb-kpi" }, `Shared Risk Budget: ${fmtRs(budget.portfolio_risk_rupees)} (${budget.portfolio_risk_pct ?? 0}%)`),
      h("span", { class: "mb-kpi" }, `Allocated Risk (Open): ${fmtRs(budget.allocated_risk_rupees)}`),
      h("span", { class: "mb-kpi" }, `Pending Order Risk: ${fmtRs(budget.pending_order_risk_rupees)}`),
      h("span", { class: "mb-kpi" }, `Remaining Risk: ${fmtRs(budget.remaining_risk_rupees)}`),
      h("span", { class: "mb-kpi" }, `Risk After Proposed: ${fmtRs(budget.risk_after_proposed_entries_rupees)}`),
      h("span", { class: "mb-kpi" }, `Equity: ${fmtRs(budget.equity_rupees)}`),
      h("span", { class: "mb-kpi" }, `Available Cash: ${fmtRs(budget.available_cash_rupees)}`),
      h("span", { class: "mb-kpi" }, `Daily Loss Headroom: ${fmtRs(budget.daily_loss_headroom_rupees)}`),
      h("span", { class: "mb-kpi" }, `Stop-Gap Buffer: +${budget.stop_gap_buffer_pct ?? 15}%`),
      h("span", { class: "mb-kpi" }, `Regime: ${inp.market_regime || "NORMAL"}`),
      h("span", { class: "mb-kpi" }, `ATR: ${inp.atr_pct ?? "--"}% · Spread: ${inp.spread_bps ?? "--"} bps`)),
    h("p", { class: "strat-note" }, "Per-strategy max risk figures are ceilings within the shared risk budget — NOT additive capital allocations. Confidence is calibrated strictly from historical recommendation accuracy, never self-reported LLM confidence."),
    h("p", { class: "strat-note" }, st.explanation || ""),
    (st.safety_clamps && st.safety_clamps.length)
      ? h("div", { class: "news-meta mb-clamps" }, `Safety clamps: ${st.safety_clamps.join(" | ")}`)
      : null);

  const overlapBanner = (corr.warnings && corr.warnings.length)
    ? h("div", { class: "strat-row mb-overlap", role: "alert" },
      h("div", { class: "strat-head" },
        badge("CORRELATED EXPOSURE WARNING", "warn"),
        h("span", { class: "news-meta" }, `Cluster risk penalty: +${fmtRs(corr.correlated_risk_penalty_rupees)}`)),
      h("ul", { class: "mb-diff-list" }, corr.warnings.map((w) => h("li", {}, w))))
    : null;

  const pendingBlock = pending ? h("div", { class: "strat-row mb-pending", role: "region", "aria-label": "Pending Main Brain Approval" },
    h("div", { class: "strat-head" },
      badge("PENDING APPROVAL", "warn"),
      h("code", {}, pending.proposal_id),
      h("span", { class: "news-meta" }, `Calibrated Confidence ${Math.round((pending.confidence || 0) * 100)}%`)),
    h("p", { class: "strat-note" }, pending.explanation || ""),
    (pending.auth_changes && pending.auth_changes.length)
      ? h("ul", { class: "mb-diff-list" }, pending.auth_changes.map((ch) =>
        h("li", {}, `${ch.display_name || ch.horizon}: ${ch.from ? "AUTHORIZED" : "OFF"} → ${ch.to ? "AUTHORIZED" : "OFF"} — ${ch.reason}`)))
      : null,
    h("div", { class: "strat-line" },
      h("button", { type: "button", class: "mb-approve", onclick: () => act(`/api/main-brain/proposals/${encodeURIComponent(pending.proposal_id)}/approve`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ reason: "ui_approved" }) }, "Approving") }, "Approve Proposal"),
      h("button", { type: "button", class: "mb-reject", onclick: () => act(`/api/main-brain/proposals/${encodeURIComponent(pending.proposal_id)}/reject`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ reason: "ui_rejected" }) }, "Rejecting") }, "Reject"))) : null;

  const curMap = (st.current_config && st.current_config.strategies) || {};
  const recMap = (st.recommended_config && st.recommended_config.strategies) || {};
  const expMap = st.strategy_explanations || {};
  const curEffPct = st.current_effective_risk_pct || {};

  const execRows = Object.keys(recMap).filter((hz) => hz !== "multibagger").map((hz) => {
    const c = curMap[hz] || {};
    const r = recMap[hz] || {};
    const cState = c.authorized ? "AUTHORIZED" : "OFF";
    const rState = r.authorized ? "AUTHORIZED" : "OFF";
    const shownCurPct = curEffPct[hz] ?? c.risk_per_trade_pct ?? "--";
    return h("tr", {},
      h("td", {}, h("strong", {}, displayNames[hz] || hz)),
      h("td", {}, badge(cState, c.authorized ? "pos" : "warn")),
      h("td", {}, badge(rState, r.authorized ? "pos" : "warn")),
      h("td", { class: "perf-num" }, `₹${c.max_trade_risk_rupees ?? "--"} / ${shownCurPct}%`),
      h("td", { class: "perf-num" }, `₹${r.max_trade_risk_rupees ?? "--"} / ${r.risk_per_trade_pct ?? "--"}%`),
      h("td", { class: "perf-num" }, `${r.max_positions ?? "--"}`),
      h("td", { class: "perf-num" }, `${r.min_score ?? "--"} / ${r.min_reward_risk ?? "--"}`),
      h("td", {}, `${r.stop_policy || "--"} / ${r.exit_policy || "--"}`),
      h("td", {}, `${r.min_hold_days ?? 0}-${r.max_hold_days ?? 0}d · ${r.eval_interval_seconds ?? "--"}s`),
      h("td", { class: "news-meta" }, expMap[hz] || ""));
  });

  const table = h("div", { class: "perf-scroll" },
    h("table", { class: "perf-table" },
      h("caption", {}, "Executable Strategies — Per-strategy max risk figures are ceilings inside the shared portfolio risk budget (NOT additive)."),
      h("thead", {}, h("tr", {},
        h("th", {}, "Strategy"), h("th", {}, "Current"), h("th", {}, "Recommended"),
        h("th", {}, "Cur Ceiling"), h("th", {}, "Rec Ceiling"), h("th", {}, "Max Pos"),
        h("th", {}, "Score / R:R"), h("th", {}, "Stop / Exit"), h("th", {}, "Hold / Eval"), h("th", {}, "Evidence & Explanation"))),
      h("tbody", {}, ...execRows)));

  const researchCard = h("div", { class: "strat-row mb-research", role: "region", "aria-label": "Research-Only Ideas" },
    h("div", { class: "strat-head" },
      h("strong", {}, displayNames.multibagger || "Multibagger Research"),
      badge("RESEARCH ONLY · ₹0 ORDER RISK", "warn"),
      h("span", { class: "news-meta" }, "Strictly isolated from executable trading risk — never enters the order path.")),
    h("p", { class: "strat-note" }, expMap.multibagger || "Research-only by policy: ₹0 order risk; never enters the order path."));

  const calcRows = Object.entries(cBreak).map(([hz, d]) =>
    h("tr", {},
      h("td", {}, h("strong", {}, displayNames[hz] || hz)),
      h("td", { class: "perf-num" }, d.research_only ? "0%" : `${d.base_risk_pct ?? "--"}%`),
      h("td", { class: "perf-num" }, d.research_only ? "-" : `x${d.combined_mult ?? "--"}`),
      h("td", { class: "perf-num" }, d.research_only ? "-" : `n=${d.oos_sample_size ?? 0} / E=${d.oos_expectancy ?? "n/a"}`),
      h("td", { class: "perf-num" }, `₹${d.final_max_trade_risk_rupees ?? 0}`),
      h("td", { class: "news-meta" }, d.formula || "")));

  const evidencePanel = h("details", { class: "strategy-history mb-evidence" },
    h("summary", {}, "Evidence & Risk Calculations"),
    h("p", { class: "strat-note" }, `Portfolio budget: ${bCalc.formula || "n/a"}`),
    h("p", { class: "strat-note" }, `Confidence calibration: ${cal.formula_summary || "n/a"} (LLM self-report used: ${cal.llm_self_report_used ? "YES" : "NO"})`),
    h("div", { class: "perf-scroll" },
      h("table", { class: "perf-table" },
        h("thead", {}, h("tr", {},
          h("th", {}, "Strategy"), h("th", {}, "Base %"), h("th", {}, "Mult"),
          h("th", {}, "OOS Evidence"), h("th", {}, "Final Ceiling"), h("th", {}, "Formula"))),
        h("tbody", {}, ...calcRows))));

  mbHost.replaceChildren(...[head, controlsRow, budgetRow, overlapBanner, pendingBlock, table, researchCard, evidencePanel].filter(Boolean));
}
window.addEventListener("nexus:view", loadMainBrain);
window.addEventListener("hashchange", loadMainBrain);
loadMainBrain();

// Autonomous paper strategies (multi-strategy engine + dynamic sizing). Backend validates and enforces everything; this only edits the book.
const stratHost = h("section", { class: "strat-sources strategy-book", "aria-labelledby": "strategy-book-h" });
tradingRiskSec?.append(stratHost);
const STRAT_DISPLAY = {
  intraday: "Intraday",
  swing: "Swing",
  short_term: "Positional",
  long_term: "Long-term",
  multibagger: "Multibagger Research",
};
const STRAT_NUM_FIELDS = [
  ["risk_per_trade_pct", "Risk/trade %", "0.05", 0.05, 5],
  ["max_trade_risk_rupees", "Max risk/trade ₹", "1", 1, 250],
  ["max_position_exposure_pct", "Max position %", "0.5", 0.5, 100],
  ["max_portfolio_exposure_pct", "Max portfolio %", "0.5", 0.5, 100],
  ["capital_rupees", "Optional cap ₹", "any", 0, null],
  ["max_positions", "Max positions", "1", 0, 10],
  ["min_confidence", "Min confidence", "0.01", 0, 1],
  ["min_score", "Min score", "1", 0, 100],
  ["min_reward_risk", "Min R:R", "0.1", 1.5, 10],
  ["stop_pct", "Stop %", "0.1", 0.1, 50],
  ["target_pct", "Target %", "0.1", 0.1, 500],
  ["min_hold_days", "Min hold days", "1", 0, 3650],
  ["max_hold_days", "Max hold days", "1", 0, 3650],
  ["max_quote_age_seconds", "Max quote age (s)", "1", 1, 86400],
  ["max_fundamental_age_days", "Max fund age (d)", "1", 1, 730],
  ["eval_interval_seconds", "Eval interval (s)", "1", 15, 604800],
];
const STOP_POLICY_OPTS = ["fixed_pct", "atr", "structure", "trailing", "thesis"];
const EXIT_POLICY_OPTS = ["same_day_square_off", "trailing_stop", "multi_week_thesis", "thesis_based", "research_only"];

async function loadStrategies() {
  if (location.hash.split("/")[0] !== "#settings") return;
  const head = h("h3", { id: "strategy-book-h" }, "Autonomous paper strategies");
  let book;
  let presetsPayload = { display_names: STRAT_DISPLAY, presets: {} };
  let historyItems = [];
  try {
    const [res, pRes, hRes] = await Promise.all([
      fetch("/api/strategies", { cache: "no-store" }),
      fetch("/api/strategies/presets", { cache: "no-store" }).catch(() => null),
      fetch("/api/strategies/history?limit=10", { cache: "no-store" }).catch(() => null),
    ]);
    if (!res.ok) throw new Error(detail(await res.json().catch(() => null)));
    book = await res.json();
    if (pRes && pRes.ok) presetsPayload = await pRes.json();
    if (hRes && hRes.ok) historyItems = (await hRes.json()).history || [];
  } catch (e) { stratHost.replaceChildren(head, stateMsg("error", `Strategies unavailable: ${e.message}`)); return; }
  const displayNames = presetsPayload.display_names || STRAT_DISPLAY;
  const msg = h("span", { class: "strat-msg", role: "status" });

  const statusBadge = (s) => {
    if (s.research_only) return badge("RESEARCH ONLY", "warn");
    return badge(s.authorized ? "AUTHORIZED" : "OFF", s.authorized ? "pos" : "warn");
  };

  const makeSelect = (name, val, options, aria) => h("select", { name, "aria-label": aria },
    options.map((opt) => h("option", { value: opt, selected: val === opt }, opt.replace(/_/g, " "))));

  const rows = Object.entries(book.strategies).map(([name, s]) => {
    const labelName = displayNames[name] || name.replace(/_/g, " ");
    return h("div", { class: "strat-row", dataset: { strategy: name } },
      h("div", { class: "strat-head" },
        h("strong", {}, labelName),
        h("label", {}, h("input", { type: "checkbox", name: "authorized", checked: !!s.authorized }), " Enabled"),
        h("label", { class: "strategy-field" }, h("input", { type: "checkbox", name: "research_only", checked: !!s.research_only }), " Research only"),
        statusBadge(s)),
      h("details", { class: "strategy-limits" }, h("summary", {}, "Limits & Policy"),
        h("div", { class: "strat-line" },
          STRAT_NUM_FIELDS.map(([key, label, step, min, max]) =>
            h("label", { class: "strategy-field" }, label, " ",
              h("input", {
                type: "number",
                name: key,
                value: s[key] == null ? "" : s[key],
                step,
                min,
                ...(max != null ? { max } : {}),
                placeholder: key === "capital_rupees" ? "Dynamic" : undefined,
                "aria-label": `${labelName} ${label}`,
              }))),
          h("label", { class: "strategy-field" }, "Entry cutoff (IST) ",
            h("input", {
              type: "text",
              name: "entry_cutoff_hhmm",
              value: s.entry_cutoff_hhmm || "",
              placeholder: "HH:MM",
              "aria-label": `${labelName} Entry cutoff`,
            })),
          h("label", { class: "strategy-field" }, "Stop policy ",
            makeSelect("stop_policy", s.stop_policy || "fixed_pct", STOP_POLICY_OPTS, `${labelName} Stop policy`)),
          h("label", { class: "strategy-field" }, "Exit policy ",
            makeSelect("exit_policy", s.exit_policy || "same_day_square_off", EXIT_POLICY_OPTS, `${labelName} Exit policy`)))));
  });

  const applyPresetToForm = (presetKey) => {
    const preset = (presetsPayload.presets || {})[presetKey];
    if (!preset || !preset.strategies) return;
    for (const row of rows) {
      const p = preset.strategies[row.dataset.strategy];
      if (!p) continue;
      // Presets NEVER auto-enable any strategy
      row.querySelector('[name="authorized"]').checked = false;
      row.querySelector('[name="research_only"]').checked = !!p.research_only;
      for (const [key] of STRAT_NUM_FIELDS) {
        const el = row.querySelector(`[name="${key}"]`);
        if (el) el.value = p[key] == null ? "" : p[key];
      }
      const cut = row.querySelector('[name="entry_cutoff_hhmm"]');
      if (cut) cut.value = p.entry_cutoff_hhmm || "";
      const sp = row.querySelector('[name="stop_policy"]');
      if (sp) sp.value = p.stop_policy || "fixed_pct";
      const ep = row.querySelector('[name="exit_policy"]');
      if (ep) ep.value = p.exit_policy || "same_day_square_off";
    }
    msg.textContent = `Loaded ${preset.label} preset (all strategies kept OFF). Click Save strategies to persist.`;
  };

  const presetButtons = Object.entries(presetsPayload.presets || {}).map(([key, p]) =>
    h("button", { type: "button", class: "strategy-preset", onclick: () => applyPresetToForm(key) }, `Load ${p.label} Preset`));

  const save = async () => {
    msg.textContent = "Saving...";
    const strategies = {};
    for (const row of rows) {
      const keyName = row.dataset.strategy;
      const orig = book.strategies[keyName] || {};
      const s = {
        authorized: row.querySelector('[name="authorized"]').checked,
        research_only: row.querySelector('[name="research_only"]').checked,
        entry_cutoff_hhmm: row.querySelector('[name="entry_cutoff_hhmm"]').value.trim() || null,
        stop_policy: row.querySelector('[name="stop_policy"]').value,
        exit_policy: row.querySelector('[name="exit_policy"]').value,
        indicator_requirements: orig.indicator_requirements || {},
        fundamental_requirements: orig.fundamental_requirements || {},
        entry_rules: orig.entry_rules || {},
        exit_rules: orig.exit_rules || {},
      };
      for (const [key] of STRAT_NUM_FIELDS) {
        const rawVal = row.querySelector(`[name="${key}"]`).value.trim();
        s[key] = (key === "capital_rupees" && rawVal === "") ? null : Number(rawVal);
      }
      strategies[keyName] = s;
    }
    try {
      const res = await fetch("/api/strategies", { method: "PUT", cache: "no-store", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ strategies }) });
      if (!res.ok) throw new Error(detail(await res.json().catch(() => null)));
      await loadStrategies();
    } catch (e) { msg.textContent = e.message; }
  };

  const rollbackTo = async (versionId) => {
    msg.textContent = `Rolling back to ${versionId}...`;
    try {
      const res = await fetch(`/api/strategies/rollback/${encodeURIComponent(versionId)}`, { method: "POST", cache: "no-store" });
      if (!res.ok) throw new Error(detail(await res.json().catch(() => null)));
      await loadStrategies();
    } catch (e) { msg.textContent = e.message; }
  };

  const historyBlock = historyItems.length ? h("details", { class: "strategy-history" },
    h("summary", {}, `Config history & rollback (${historyItems.length})`),
    h("div", { class: "strat-history-list" }, historyItems.map((item) =>
      h("div", { class: "strat-line" },
        h("code", {}, item.version_id),
        h("span", { class: "news-meta" }, `${item.reason || "manual"} · enabled: ${(item.enabled_strategies || []).join(", ") || "none"}`),
        h("button", { type: "button", class: "strategy-rollback", onclick: () => rollbackTo(item.version_id) }, "Rollback"))))) : null;

  stratHost.replaceChildren(head,
    h("p", { class: "strat-note" }, "Paper only. Dynamic risk-based sizing replaces rigid strategy capital buckets. Every strategy is independent and stays OFF until you enable it; Multibagger Research defaults to RESEARCH ONLY. Sessions, 5 specialist approvals, investor gates, Risk Guardian, and Emergency Stop always apply."),
    presetButtons.length ? h("div", { class: "strat-row" }, h("div", { class: "strat-line strategy-presets" }, ...presetButtons)) : null,
    ...rows,
    h("div", { class: "strat-row" }, h("div", { class: "strat-line" }, h("button", { type: "button", class: "strategy-save", onclick: save }, "Save strategies"), msg)),
    historyBlock);
}
window.addEventListener("nexus:view", loadStrategies);
window.addEventListener("hashchange", loadStrategies);
loadStrategies();

// Trading mode. The backend owns the lock (code constant); this only displays readiness and relays a mode request. A refused REAL request is shown verbatim, never as a switch.
const modeHost = h("section", { class: "mode-sources", "aria-labelledby": "trading-mode-h" });
const brokerHost = h("div", { class: "mode-broker" });
tradingRiskSec?.append(modeHost);
let brokerMounted = false;
let modeNote = "";

async function mountBroker() {
  if (brokerMounted) return;
  brokerMounted = true;
  try {
    const mod = await import("/assets/ws/broker-config.js");
    await mod.mountBrokerConfig(brokerHost);
  } catch { brokerHost.replaceChildren(stateMsg("error", "Broker configuration unavailable")); }
}

async function loadMode() {
  if (location.hash.split("/")[0] !== "#settings") return;
  const head = h("h3", { id: "trading-mode-h" }, "Trading mode");
  let r;
  try {
    const res = await fetch("/api/trading-mode", { cache: "no-store" });
    if (!res.ok) throw new Error(res.status === 404 ? "endpoint not available" : detail(await res.json().catch(() => null)));
    r = await res.json();
  } catch (e) { modeHost.replaceChildren(head, stateMsg("error", `Trading mode unavailable: ${e.message}`)); return; }
  const msg = h("span", { class: "mode-msg", role: "status" }, modeNote);
  const radios = ["PAPER", "REAL"].map((m) => h("label", {}, h("input", { type: "radio", name: "trading-mode", value: m, checked: m === r.mode }), ` ${m}`));
  const apply = async () => {
    const mode = modeHost.querySelector('[name="trading-mode"]:checked')?.value;
    msg.textContent = "Requesting...";
    try {
      const res = await fetch("/api/trading-mode", { method: "PUT", cache: "no-store", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ mode }) });
      const json = await res.json().catch(() => null);
      modeNote = res.ok ? `Mode set to ${mode}.` : `Refused (${res.status}): ${detail(json)}. Mode unchanged.`;
    } catch (e) { modeNote = `Request failed: ${e.message}. Mode unchanged.`; }
    await loadMode();
  };
  modeHost.replaceChildren(head,
    h("div", { class: "mode-row mode-head" }, h("span", {}, "Current mode"), badge(r.mode, ""), h("span", {}, "Effective"), badge(r.effective_mode, "pos")),
    r.real_locked ? h("div", { class: "mode-row mode-locked", role: "status" }, h("strong", {}, "REAL TRADING LOCKED"), h("span", {}, r.lock_reason || "")) : null,
    h("ul", { class: "mode-checks", "aria-label": "Readiness checklist" }, (r.checks || []).map((c) =>
      h("li", { class: `mode-check ${c.ok ? "ok" : "bad"}`, dataset: { ok: String(!!c.ok) } }, badge(c.ok ? "OK" : "NOT OK", c.ok ? "pos" : "neg"), " ", h("strong", {}, c.name), " ", h("span", { class: "mode-detail" }, c.detail || "")))),
    h("div", { class: "mode-row" }, h("div", { class: "mode-line", role: "radiogroup", "aria-label": "Trading mode" }, ...radios,
      h("button", { type: "button", class: "mode-apply", onclick: apply }, "Request mode"), msg)),
    brokerHost);
  mountBroker();
}
window.addEventListener("nexus:view", loadMode);
window.addEventListener("hashchange", loadMode);
loadMode();

// Performance log (MR-58/60). Collapsed by default (one Tab stop); loads only when opened. Backend owns the data and the toggle.
const perfBody = h("div", { class: "perf-body", "aria-live": "polite" });
const perfMinutes = h("select", { id: "perf-minutes", onchange: () => loadPerf() },
  [[5, "Last 5 min"], [15, "Last 15 min"], [60, "Last hour"], [1440, "Last 24 hours"]].map(([v, t]) => h("option", { value: v, selected: v === 15 }, t)));
const perfPanel = h("details", { class: "perf-panel", ontoggle: (e) => { if (e.target.open) loadPerf(); } }, h("summary", {}, "Performance log"),
  h("div", { class: "perf-controls" }, h("label", { for: "perf-minutes" }, "Window "), perfMinutes,
    h("button", { type: "button", class: "perf-refresh", onclick: () => loadPerf() }, "Refresh")), perfBody);
document.querySelector('section[data-views="settings"]')?.append(h("section", { class: "perf-sources", "aria-labelledby": "perf-h" },
  h("h3", { id: "perf-h" }, "Performance"), perfPanel));

async function perfSet(enabled) {
  try {
    const res = await fetch("/api/perf/settings", { method: "PUT", cache: "no-store", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ enabled }) });
    if (!res.ok) throw new Error(detail(await res.json().catch(() => null)));
  } catch (e) { perfBody.prepend(stateMsg("error", `Could not change logging: ${e.message}`)); return; }
  loadPerf();
}

async function loadPerf() {
  let r;
  try {
    const res = await fetch(`/api/perf/summary?minutes=${perfMinutes.value}`, { cache: "no-store" });
    if (!res.ok) throw new Error(detail(await res.json().catch(() => null)));
    r = await res.json();
  } catch (e) { perfBody.replaceChildren(stateMsg("error", `Performance log unavailable: ${e.message}`)); return; }
  const ms = (v) => (Math.round(v * 10) / 10).toLocaleString();
  perfBody.replaceChildren(
    h("label", { class: "perf-toggle" }, h("input", { type: "checkbox", checked: r.enabled, onchange: (e) => perfSet(e.target.checked) }), " Write performance log (local files, timings only)"),
    r.dropped ? h("p", { class: "perf-note" }, `${r.dropped} event(s) dropped because the log queue was full.`) : null,
    r.rows.length ? h("div", { class: "perf-scroll" }, h("table", { class: "perf-table" },
      h("caption", {}, "Slowest first (by p95), milliseconds"),
      h("thead", {}, h("tr", {}, ["Kind", "Name", "Count", "p50", "p95", "p99", "Max", "Errors"].map((t) => h("th", { scope: "col" }, t)))),
      h("tbody", {}, r.rows.map((x) => h("tr", {}, h("td", {}, x.kind), h("th", { scope: "row" }, x.name),
        [x.count, ms(x.p50), ms(x.p95), ms(x.p99), ms(x.max), x.errors].map((v) => h("td", { class: "perf-num" }, v)))))))
      : stateMsg("empty", r.enabled ? "No timings recorded in this window yet." : "Performance logging is off."));
}

// Learning Loop v2 settings (predeclared criteria & budgets). Backend validates and audits every change; localhost-guarded.
const learningHost = h("section", { class: "strat-sources learning-settings", "aria-labelledby": "learning-settings-h" });
tradingRiskSec?.append(learningHost);

const LEARNING_NUMERIC_FIELDS = [
  { key: "min_total_signals", label: "Min total signals", min: 30, max: 50000, step: 1, hint: "30–50000" },
  { key: "min_holdout_signals", label: "Min holdout signals", min: 10, max: 20000, step: 1, hint: "10–20000 (< total)" },
  { key: "min_lesson_sample", label: "Min lesson sample", min: 5, max: 5000, step: 1, hint: "5–5000" },
  { key: "min_calibration_sample", label: "Min calibration sample", min: 30, max: 5000, step: 1, hint: "30–5000" },
  { key: "lesson_expiry_days", label: "Lesson expiry (days)", min: 1, max: 365, step: 1, hint: "1–365" },
  { key: "control_expiry_days", label: "Control expiry (days)", min: 1, max: 180, step: 1, hint: "1–180" },
  { key: "cooldown_hours", label: "Cooldown (hours)", min: 1, max: 720, step: 1, hint: "1–720" },
  { key: "max_drawdown_pct", label: "Max drawdown %", min: 0.5, max: 70, step: 0.5, hint: "step 0.5, max 70" },
  { key: "downgrade_lcb_floor_r", label: "Downgrade LCB floor (R)", min: -5, max: 2, step: 0.1, hint: "step 0.1, -5 to 2" },
  { key: "learning_ai_daily_calls", label: "Learning AI daily calls", min: 0, max: 100, step: 1, hint: "0–100, free-only offline quota" },
];

const LEARNING_CHECKS = [
  { key: "advisory_notes_enabled", label: "Advisory historical notes (untrusted context only)" },
  { key: "agent_predictions_enabled", label: "Optional specialist falsifiable predictions" },
];

let learningStatusNote = "";

function learningDetail(j) {
  if (typeof j?.detail === "string") return j.detail;
  if (Array.isArray(j?.detail) && j.detail.length) return j.detail.map((d) => d?.msg || "Invalid value").join("; ");
  return "Request refused";
}

async function loadLearningSettings() {
  if (location.hash.split("/")[0] !== "#settings") return;
  const head = h("h3", { id: "learning-settings-h" }, "Learning Loop v2");
  let cfg;
  try {
    const res = await fetch("/api/learning/settings", { cache: "no-store" });
    const json = await res.json().catch(() => null);
    if (!res.ok) throw new Error(res.status === 404 ? "endpoint not available" : learningDetail(json));
    cfg = json;
  } catch (e) {
    learningHost.replaceChildren(head, stateMsg("error", `Learning settings unavailable: ${e.message}`));
    return;
  }

  const statusEl = h("span", { class: "news-msg", role: "status", "aria-live": "polite" }, learningStatusNote);
  const checkInputs = {};
  const numInputs = {};

  const checkRows = LEARNING_CHECKS.map(({ key, label }) => {
    const id = `ll-${key}`;
    const input = h("input", { id, type: "checkbox", name: key, checked: !!cfg[key] });
    checkInputs[key] = input;
    return h("div", { class: "strat-line" }, input, h("label", { for: id }, label));
  });

  const numericRows = LEARNING_NUMERIC_FIELDS.map(({ key, label, min, max, step, hint }) => {
    const id = `ll-${key}`;
    const hintId = `ll-${key}-hint`;
    const input = h("input", {
      id,
      type: "number",
      name: key,
      value: cfg[key] ?? "",
      min,
      max,
      step,
      required: true,
      "aria-describedby": hintId,
    });
    numInputs[key] = input;
    return h("div", { class: "strategy-field" },
      h("label", { for: id }, label),
      input,
      h("small", { id: hintId, class: "news-meta" }, `(${hint})`));
  });

  const pauseBtn = h("button", {
    type: "button",
    class: "learning-pause-btn",
    onclick: async () => {
      const nextPaused = !cfg.paused;
      statusEl.textContent = nextPaused ? "Pausing learning..." : "Resuming learning...";
      try {
        const res = await fetch("/api/learning/pause", {
          method: "POST",
          cache: "no-store",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ paused: nextPaused, reason: "operator_settings_toggle" }),
        });
        const json = await res.json().catch(() => null);
        if (!res.ok) throw new Error(learningDetail(json));
        learningStatusNote = nextPaused ? "Learning paused (audited)." : "Learning resumed (audited).";
        await loadLearningSettings();
      } catch (e) {
        statusEl.textContent = `Could not update pause state: ${e.message}`;
      }
    },
  }, cfg.paused ? "Resume learning" : "Pause learning");

  const submitBtn = h("button", { type: "submit", class: "learning-save" }, "Save learning settings");

  const form = h("form", {
    id: "learning-settings-form",
    class: "strat-row",
    onsubmit: async (e) => {
      e.preventDefault();
      if (!form.reportValidity()) return;
      const payload = { ...cfg };
      for (const { key } of LEARNING_CHECKS) payload[key] = checkInputs[key].checked;
      payload.paused = Boolean(cfg.paused);
      for (const { key } of LEARNING_NUMERIC_FIELDS) payload[key] = Number(numInputs[key].value);
      if (payload.min_holdout_signals >= payload.min_total_signals) {
        statusEl.textContent = "Min holdout signals must be strictly less than min total signals.";
        return;
      }
      submitBtn.disabled = true;
      statusEl.textContent = "Saving...";
      try {
        const res = await fetch("/api/learning/settings", {
          method: "PUT",
          cache: "no-store",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        const json = await res.json().catch(() => null);
        if (!res.ok) throw new Error(learningDetail(json));
        learningStatusNote = "Learning settings saved (audited).";
        await loadLearningSettings();
      } catch (err) {
        statusEl.textContent = `Save refused: ${err.message}`;
      } finally {
        submitBtn.disabled = false;
      }
    },
  },
    h("fieldset", { class: "strat-row" },
      h("legend", {}, "Learning Loop v2 (Predeclared Criteria & Budgets)"),
      h("div", { class: "strat-head" },
        badge(cfg.paused ? "PAUSED" : "ACTIVE", cfg.paused ? "warn" : "pos"),
        pauseBtn),
      ...checkRows,
      h("div", { class: "strat-line" }, ...numericRows)),
    h("div", { class: "strat-line" }, submitBtn, statusEl));

  learningHost.replaceChildren(
    head,
    h("p", { class: "strat-note" }, "Changes are localhost-guarded, audited, and editable only by the human operator. Evolver cannot modify these criteria. Paid Gemini Slot #1 is never used."),
    form);
}

window.addEventListener("nexus:view", loadLearningSettings);
window.addEventListener("hashchange", loadLearningSettings);
loadLearningSettings();
