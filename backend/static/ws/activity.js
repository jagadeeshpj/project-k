import { h, panel, table, badge, stateMsg, subview, onView, poll, safeRead, fmtTime, fmtUpdated, updatedTag, fmtMoney, fmtNum, selectSymbol } from "/assets/ws/ui.js";
import { mountGatePanel, newsRiskTable } from "/assets/ws/gate-panel.js";

// Unified ACTIVITY & AUDIT workspace (#activity; keeps #decisions/* compatibility routes intact).
// Master-detail layout with 8 filters: Decisions | Alerts | News Risks | Trades | Sessions | Audit | Holds & Blocks | Learning.
// Timeline is a sort option (NOT a tab). Alerts never execute trades. Audit records are immutable.

const FILTERS = [
  ["decisions", "Decisions"],
  ["alerts", "Alerts"],
  ["news-risks", "News Risks"],
  ["trades", "Trades"],
  ["sessions", "Sessions"],
  ["audit", "Audit"],
  ["holds-blocks", "Holds & Blocks"],
  ["learning", "Learning"],
];
const LEARNING_TABS = [
  ["mistakes", "Mistakes"],
  ["lessons", "Lessons"],
  ["controls", "Controls"],
  ["critic", "Critic Journal"],
  ["proposals", "Proposals"],
  ["bugs", "Bugs"],
];
const ALIAS = { all: "decisions", timeline: "decisions", holds: "holds-blocks" };
const LOOK = { BUY: "pos", SELL: "neg", HOLD: "warn", WAIT: "info", REJECT: "neg", INCOMPLETE: "warn" };

let root = null;
const S = {
  filter: "decisions",
  learningTab: "mistakes",
  learningSelectedId: null,
  q: "",
  sort: "timeline", // timeline | symbol | severity
  selectedId: null,
  items: [],
};

const paise = (v) => (v == null ? null : v / 100);
const HOLD_TIP = "Hold off — entry not approved (you do not hold this stock)";
const decBadge = (a) => {
  if (a === "HOLD") {
    const el = badge("HOLD OFF", "warn");
    el.title = HOLD_TIP;
    return el;
  }
  return badge(a || "—", LOOK[a] || "");
};
const reasonOf = (r) => {
  const crit = (r.reports || []).find((x) => x.agent === "Critical Review" && x.gate)?.gate;
  return r.reason || crit?.reasons?.join("; ") || (r.reports || []).find((x) => x.verdict !== "BUY" && x.rationale)?.rationale
    || (r.reports || []).find((x) => x.rationale)?.rationale
    || (r.action === "BUY" ? "5/5 specialist BUY consensus" : "not recorded");
};

function resolveFilter() {
  const raw = subview("decisions");
  if (raw === "timeline") { S.sort = "timeline"; return "decisions"; }
  return FILTERS.some(([id]) => id === raw) ? raw : (ALIAS[raw] || "decisions");
}

function sortedItems(items) {
  const q = S.q.trim().toLowerCase();
  const list = items.filter((it) => !q || `${it.symbol || ""} ${it.title || ""} ${it.subtitle || ""} ${it.status || ""}`.toLowerCase().includes(q));
  list.sort((a, b) => {
    if (S.sort === "symbol") return String(a.symbol || "").localeCompare(String(b.symbol || ""));
    if (S.sort === "severity") return (b.severity || 0) - (a.severity || 0) || (b.ts || 0) - (a.ts || 0);
    return (b.ts || 0) - (a.ts || 0); // timeline: newest first
  });
  return list;
}

async function renderNewsInfluence(box, ni) {
  if (!ni) { box.replaceChildren(h("p", { class: "act-muted" }, "No news influence recorded for this decision.")); return; }
  const given = ni.given ?? [];
  const stories = await Promise.all(given.slice(0, 10).map(async (id) => (await safeRead(`news/stories/${id}`)).data ?? { id, missing: true }));
  const safeUrl = (u) => /^https?:\/\//i.test(u || "") && !/\s/.test(u);
  box.replaceChildren(
    ...[
      h("dl", { class: "act-kv" },
        h("dt", {}, "Items given to the News specialist"), h("dd", {}, String(given.length)),
        h("dt", {}, "Downgraded by unverified news"), h("dd", {}, ni.downgraded ? "yes" : "no"),
        h("dt", {}, "Blocked by a news risk"), h("dd", {}, ni.risk_block != null ? `yes (risk #${ni.risk_block})` : "no")),
      given.length ? h("ul", { style: "margin:4px 0 0;padding-left:18px;font-size:12px" }, stories.map((s) => (s.missing
        ? h("li", {}, `Story #${s.id}: details unavailable`)
        : h("li", {}, s.title, ` (${String(s.best_class ?? "unclassified").replaceAll("_", " ")}) `,
          ...(s.items || []).filter((i) => safeUrl(i.link)).slice(0, 2).map((i) => h("a", { href: i.link, target: "_blank", rel: "noopener noreferrer", style: "color:var(--accent)" }, ` ${i.source || "link"} `)))))) : null,
    ].filter(Boolean));
}

async function renderDecisionDetail(host, id) {
  host.replaceChildren(stateMsg("loading", "Loading decision detail…"));
  const { data: d, error } = await safeRead(`workstation/decision/${id}`);
  if (error) { host.replaceChildren(stateMsg("error", `Decision detail unavailable: ${error}`)); return; }
  const gateHost = h("div", {});
  const newsBox = h("div", {}, stateMsg("loading", "Loading news influence…"));
  const opp = d.opportunity || {};
  const cd = d.candidate_details || {};
  const objections = (d.reports || []).flatMap((r) => (r.objections || []).filter(Boolean).map((o) => `${r.agent}: ${o}`));
  const links = (opp.evidence_links || []).filter((l) => /^https:\/\//.test(l.ref));
  const earlier = S.items.filter((x) => x.symbol === d.symbol && String(x.id) !== String(d.id)).slice(0, 5);

  host.replaceChildren(
    h("div", { class: "act-sec" },
      h("div", { style: "display:flex;gap:8px;align-items:center;flex-wrap:wrap" },
        h("strong", {}, `${d.symbol}${d.name ? ` · ${d.name}` : ""}`),
        decBadge(d.action),
        d.action === "HOLD" ? h("span", { class: "act-muted" }, "Entry not approved (not an open position)") : null,
        h("span", { class: "act-muted" }, `Score ${d.score ?? "—"} · ${fmtTime(d.created_at)}`),
        h("button", { type: "button", class: "act-btn", style: "margin-left:auto", onclick: () => { selectSymbol(d.symbol); location.hash = "#ai-research"; } }, "Open in AI Research"))),
    h("div", { class: "act-sec" }, h("h3", {}, "Five Specialist Reviews"),
      h("div", { class: "act-table-wrap" }, table([
        { key: "agent", label: "Specialist" },
        { key: "verdict", label: "Verdict", render: (r) => badge(r.verdict, r.verdict === "BUY" ? "pos" : r.verdict === "REJECT" ? "neg" : "warn") },
        { key: "rationale", label: "Rationale" },
        { key: "source", label: "Source" },
      ], d.reports || [], { empty: "No specialist reviews recorded." }))),
    h("div", { class: "act-sec" }, h("h3", {}, "Evidence & Missing Data"),
      h("dl", { class: "act-kv" },
        h("dt", {}, "Available"), h("dd", {}, cd.evidence_available?.join(", ") || "not recorded"),
        h("dt", {}, "Missing"), h("dd", {}, cd.evidence_missing?.length ? cd.evidence_missing.join(", ") : "none")),
      links.length ? h("ul", { style: "margin:0;padding-left:18px;font-size:12px" }, links.map((l) => h("li", {}, h("a", { href: l.ref, target: "_blank", rel: "noopener noreferrer", style: "color:var(--accent)" }, l.ref)))) : null),
    h("div", { class: "act-sec" }, h("h3", {}, "News influence"), newsBox),
    h("div", { class: "act-sec" }, h("h3", {}, "Objections / Downside Risks"),
      objections.length ? h("ul", { style: "margin:0;padding-left:18px;font-size:12px" }, objections.map((o) => h("li", {}, o))) : h("p", { class: "act-muted" }, "No objections recorded.")),
    h("div", { class: "act-sec" }, h("h3", {}, "Investor Gate (Read-Only)"), gateHost),
    h("div", { class: "act-sec" }, h("h3", {}, `Earlier decisions for ${d.symbol}`),
      earlier.length ? h("ul", { style: "margin:0;padding-left:18px;font-size:12px" }, earlier.map((x) => h("li", {}, `${fmtTime(x.ts)} · ${x.status} · ${x.subtitle}`))) : h("p", { class: "act-muted" }, "No earlier decisions for this symbol.")));
  mountGatePanel(gateHost, d.symbol).catch(() => {});
  renderNewsInfluence(newsBox, cd.news_influence).catch(() => {});
}

async function fetchForFilter() {
  if (S.filter === "decisions") {
    const r = await safeRead("decision-centre/list");
    if (r.error) return { error: r.error };
    return { items: (r.data || []).map((d) => ({ id: d.id, ts: Date.parse(d.created_at) / 1000 || 0, symbol: d.symbol, title: d.action, status: d.action, subtitle: reasonOf(d), severity: d.action === "REJECT" ? 3 : d.action === "HOLD" ? 2 : 1, raw: d })) };
  }
  if (S.filter === "alerts") {
    const [ofRes, evRes] = await Promise.all([safeRead("order-flow/alerts?limit=60"), safeRead("workstation/events")]);
    const items = [];
    for (const a of ofRes.data?.alerts || []) {
      items.push({ id: `of-${a.id}`, ts: a.ts || 0, symbol: a.symbol, title: a.alert_type?.replaceAll("_", " "), status: a.acknowledged ? "ACKED" : `P${a.priority}`, subtitle: a.reason, severity: a.priority === 1 ? 3 : 2, raw: { kind: "of", ...a } });
    }
    for (const e of evRes.data?.events || []) {
      items.push({ id: `ev-${e.id || e.created}`, ts: (e.created || 0) / 1000, symbol: e.category, title: e.category, status: `S${e.severity ?? 1}`, subtitle: e.message, severity: e.severity || 1, raw: { kind: "ev", ...e } });
    }
    return { items };
  }
  if (S.filter === "news-risks") {
    const r = await safeRead("news/risks?state=all");
    if (r.error) return { error: r.error };
    return { rawTable: (r.data?.risks || []).length ? newsRiskTable(r.data.risks) : stateMsg("empty", "No news risks recorded."), items: [] };
  }
  if (S.filter === "trades") {
    const [pRes, jRes] = await Promise.all([safeRead("guardian/positions"), safeRead("portfolio/journal/export?format=json")]);
    const items = [];
    for (const t of pRes.data?.today_trades || []) items.push({ id: `t-${t.id || Math.random()}`, ts: t.executed_at || Date.now() / 1000, symbol: t.symbol, title: `FILL ${t.side} ${t.quantity}`, status: "SIMULATED FILL", subtitle: `₹${fmtNum(t.price)} · Fees ${fmtMoney(paise(t.fee_paise))}`, severity: 1, raw: t });
    for (const o of pRes.data?.pending_orders || []) items.push({ id: `p-${o.id}`, ts: o.created_at || Date.now() / 1000, symbol: o.symbol, title: `PENDING ${o.side} ${o.quantity}`, status: o.state, subtitle: o.order_type, severity: 2, raw: o });
    for (const o of pRes.data?.rejected_orders || []) items.push({ id: `r-${o.id}`, ts: o.at || o.created_at || 0, symbol: o.symbol, title: `REJECTED ${o.side} ${o.quantity}`, status: "REJECTED", subtitle: o.reason, severity: 3, raw: o });
    for (const x of (jRes.data || []).slice(-30)) {
      const istIso = x.date && x.time_ist ? `${x.date}T${String(x.time_ist).trim()}+05:30` : null;
      const parsedTs = istIso ? Date.parse(istIso) : Date.parse(x.date);
      items.push({ id: `j-${x.record_id || Math.random()}`, ts: Number.isFinite(parsedTs) ? parsedTs / 1000 : 0, symbol: x.symbol, title: `${x.record_type} ${x.side}`, status: x.outcome || "RECORD", subtitle: x.net_pnl_paise != null ? `Net ${fmtMoney(paise(x.net_pnl_paise))}` : (x.trade_reason || ""), severity: 1, raw: x });
    }
    return { items };
  }
  if (S.filter === "sessions") {
    const r = await safeRead("sessions");
    if (r.error) return { error: r.error };
    const info = (x) => { try { return JSON.parse(x.summary || "null"); } catch { return {}; } };
    return { items: (r.data?.recent || []).map((x) => {
      const sum = info(x) || {};
      return { id: x.id, ts: x.started || 0, symbol: x.trading_day, title: `Session ${String(x.id).slice(0, 8)}`, status: x.state, subtitle: `Fills: ${sum.fills ?? 0} · Realized: ${fmtMoney(paise(sum.realized_paise))} · AI calls: ${sum.ai_calls ?? 0}`, severity: 1, raw: x };
    }) };
  }
  if (S.filter === "audit") {
    const r = await safeRead("workstation/events");
    if (r.error) return { error: r.error };
    return { items: (r.data?.events || []).map((e, i) => ({ id: `aud-${e.id || i}`, ts: (e.created || 0) / 1000, symbol: String(e.category || "SYSTEM").toUpperCase(), title: String(e.category || "EVENT"), status: `SEV ${e.severity ?? 1}`, subtitle: e.message, severity: e.severity || 1, raw: e })) };
  }
  if (S.filter === "learning") {
    const [sumRes, misRes, lesRes, ctlRes, criRes, proRes, bugRes] = await Promise.all([
      safeRead("learning/summary"),
      safeRead("learning/mistakes"),
      safeRead("learning/lessons"),
      safeRead("learning/controls"),
      safeRead("learning/critic"),
      safeRead("learning/proposals"),
      safeRead("learning/bugs"),
    ]);
    const errors = [
      sumRes.error && `summary: ${sumRes.error}`,
      misRes.error && `mistakes: ${misRes.error}`,
      lesRes.error && `lessons: ${lesRes.error}`,
      ctlRes.error && `controls: ${ctlRes.error}`,
      criRes.error && `critic: ${criRes.error}`,
      proRes.error && `proposals: ${proRes.error}`,
      bugRes.error && `bugs: ${bugRes.error}`,
    ].filter(Boolean);
    if (errors.length === 7) return { error: errors[0] };
    return {
      learning: {
        summary: sumRes.data || {},
        mistakes: misRes.data,
        lessons: lesRes.data,
        controls: ctlRes.data,
        critic: criRes.data || {},
        proposals: proRes.data,
        bugs: bugRes.data,
        errors,
      },
      items: [],
    };
  }
  // holds-blocks
  const [hRes, nrRes] = await Promise.all([safeRead("decision-centre/holds"), safeRead("news/risks?state=all")]);
  if (hRes.error) return { error: hRes.error };
  return { holdsData: hRes.data, risksData: nrRes.data?.risks || [], items: [] };
}

const SOURCE_TONE = { PAPER: "pos", SHADOW: "info", BACKTEST: "warn", SYNTHETIC: "neg", FIXTURE: "neg", LEGACY: "warn", UNVALIDATED: "warn" };
const VAL_TONE = { ACCEPT_FOR_REVIEW: "pos", REJECT: "neg", INSUFFICIENT_DATA: "warn" };
const sourceBadge = (src) => {
  const s = String(src || "SHADOW").toUpperCase();
  const el = badge(s, SOURCE_TONE[s] || "info");
  el.classList.add("act-src-badge");
  return el;
};
const asList = (raw, keys = []) => {
  if (Array.isArray(raw)) return raw;
  if (!raw || typeof raw !== "object") return [];
  for (const k of [...keys, "items", "rows", "results", "data"]) {
    if (Array.isArray(raw[k])) return raw[k];
  }
  return [];
};
const fmtVal = (v) => (v == null ? "—" : typeof v === "object" ? JSON.stringify(v) : String(v));
const fmtJson = (v) => {
  if (v == null || v === "") return "—";
  if (typeof v === "string") {
    try { return JSON.stringify(JSON.parse(v), null, 2); } catch { return v; }
  }
  try { return JSON.stringify(v, null, 2); } catch { return String(v); }
};
const scrollWrap = (label, child) => h("div", { tabindex: "0", role: "region", "aria-label": label, class: "act-table-wrap act-scroll-region" }, child);

function renderLearningSection(host, data, rerender) {
  const sum = data.summary || {};
  const readiness = sum.data_readiness || sum;
  const labeledTotal = Number(readiness.labeled_total ?? 0);
  const minTotal = Number(readiness.min_total_signals ?? 300);
  const minHoldout = Number(readiness.min_holdout_signals ?? 100);
  const pct = minTotal > 0 ? Math.min(100, Math.round((labeledTotal / minTotal) * 1000) / 10) : 0;
  const insufficient = labeledTotal < minTotal;

  const statusMsg = h("div", { class: "act-status-msg", role: "status", "aria-live": "polite" });
  const announce = (text, tone = "info") => {
    statusMsg.dataset.tone = tone;
    statusMsg.textContent = text;
  };

  const mistakes = asList(data.mistakes, ["mistakes"]);
  const lessons = asList(data.lessons, ["lessons"]);
  const controls = asList(data.controls, ["controls"]);
  const proposals = asList(data.proposals, ["proposals", "queue"]);
  const bugs = asList(data.bugs, ["bugs"]);
  const critic = data.critic || {};
  const paperTrades = asList(critic.paper_trades, ["paper_trades"]);
  const shadowCandidates = asList(critic.shadow_candidates, ["shadow_candidates"]);
  const criticSummary = critic.summary || {};
  const paperSum = criticSummary.PAPER || { count: paperTrades.length };
  const shadowSum = criticSummary.SHADOW || { count: shadowCandidates.length };

  const banner = h("div", {
    class: `act-learn-banner ${insufficient ? "is-insufficient" : "is-ready"}`,
    role: "note",
    dataset: { testid: "learning-readiness-banner" },
  },
  h("div", { class: "act-learn-banner-top" },
    badge(insufficient ? "INSUFFICIENT_DATA" : "READY_FOR_VALIDATION", insufficient ? "warn" : "pos"),
    h("strong", {}, `Data Readiness: ${labeledTotal} / ${minTotal} labeled signals (${pct}%)`),
    h("span", { class: "act-muted" }, `Holdout requirement: ${minHoldout} signals`),
    badge("OFFLINE ONLY", "info")),
  h("div", { class: "act-learn-progress", "aria-hidden": "true" },
    h("div", { class: "act-learn-progress-bar", style: `width:${pct}%` })),
  h("p", { class: "act-muted", style: "margin:0" },
    insufficient
      ? "INSUFFICIENT_DATA — Validation remains blocked until minimum labeled signal thresholds are met. No profitability claimed. Zero authority over live orders."
      : "No profitability claimed. All learning outputs require human review and promote to MONITOR only (never paper-authorized)."),
  data.errors?.length ? h("p", { class: "act-muted", style: "margin:0;color:var(--warn)" }, `Partial read warnings: ${data.errors.join(" · ")}`) : null);

  const counts = {
    mistakes: mistakes.length,
    lessons: lessons.length,
    controls: controls.length,
    critic: paperTrades.length + shadowCandidates.length,
    proposals: proposals.length,
    bugs: bugs.length,
  };
  const subTabs = h("div", { class: "act-subtabs", role: "group", "aria-label": "Learning Loop v2 sections" },
    LEARNING_TABS.map(([id, label]) => h("button", {
      type: "button",
      class: "act-subtab",
      dataset: { testid: `learning-tab-${id}` },
      "aria-pressed": String(S.learningTab === id),
      onclick: () => { S.learningTab = id; S.learningSelectedId = null; paintBody(); updateTabs(); },
    }, `${label} (${counts[id] ?? 0})`)));
  const updateTabs = () => {
    subTabs.querySelectorAll("button").forEach((btn) => {
      const id = btn.dataset.testid?.replace("learning-tab-", "");
      btn.setAttribute("aria-pressed", String(S.learningTab === id));
    });
  };

  const bodyHost = h("div", { class: "act-learn-body" });
  const detailHost = h("div", {}, stateMsg("empty", "Select a row to inspect full details, provenance, and evidence."));

  const paintRowTable = (label, headers, rows, renderRow, emptyText) => {
    if (!rows.length) return stateMsg("empty", emptyText);
    return scrollWrap(label, h("table", { class: "ws-table act-table act-learn-table" },
      h("thead", {}, h("tr", {}, headers.map((t) => h("th", { scope: "col" }, t)))),
      h("tbody", {}, rows.map((row) => renderRow(row)))));
  };

  const postAction = async (url, payload, okMessage) => {
    try {
      const res = await fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const j = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(typeof j.detail === "string" ? j.detail : `Request failed (${res.status})`);
      announce(okMessage(j), "pos");
      await rerender();
    } catch (err) {
      announce(err.message || "Action failed", "neg");
    }
  };

  const paintMistakes = () => {
    const q = S.q.trim().toLowerCase();
    const rows = mistakes.filter((m) => !q || `${m.symbol || ""} ${m.mistake_class || ""} ${m.horizon || ""} ${m.verdict || ""} ${m.data_source || ""}`.toLowerCase().includes(q));
    const listEl = paintRowTable(
      "Mistake ledger",
      ["Time", "Symbol", "Horizon", "Class", "Verdict", "Source", "Conf.", "Repeats"],
      rows,
      (m) => h("tr", {
        class: "act-row",
        "aria-selected": String(S.learningSelectedId) === `m-${m.id}` ? "true" : null,
        onclick: () => {
          S.learningSelectedId = `m-${m.id}`;
          detailHost.replaceChildren(
            h("div", { class: "act-sec" },
              h("div", { class: "act-row-head" },
                h("strong", {}, `${m.symbol} · ${m.mistake_class}`),
                sourceBadge(m.data_source),
                badge(m.verdict || "—", m.is_win ? "pos" : "warn")),
              h("dl", { class: "act-kv" },
                h("dt", {}, "Mistake ID"), h("dd", {}, String(m.id ?? "—")),
                h("dt", {}, "Horizon"), h("dd", {}, m.horizon || "—"),
                h("dt", {}, "Confidence"), h("dd", {}, m.classifier_confidence != null ? fmtNum(m.classifier_confidence) : "—"),
                h("dt", {}, "Regime"), h("dd", {}, m.regime || "—"),
                h("dt", {}, "Strategy / Prompt / Model"), h("dd", {}, `${m.strategy_version || "—"} / ${m.prompt_version || "—"} / ${m.model_version || "—"}`),
                h("dt", {}, "Evidence Hash"), h("dd", {}, m.evidence_hash || "—"),
                h("dt", {}, "Cost (R)"), h("dd", {}, m.cost_r != null ? fmtNum(m.cost_r) : "—"),
                h("dt", {}, "Blocked Candidate"), h("dd", {}, m.is_blocked_candidate ? "yes" : "no"),
                h("dt", {}, "Created"), h("dd", {}, m.created_at ? fmtTime(m.created_at) : "—")),
              h("h3", {}, "Classifier Evidence"),
              h("pre", { class: "act-pre" }, fmtJson(m.classifier_evidence ?? m.classifier_evidence_json)),
              m.counterfactual || m.counterfactual_json ? h("h3", {}, "Counterfactual") : null,
              m.counterfactual || m.counterfactual_json ? h("pre", { class: "act-pre" }, fmtJson(m.counterfactual ?? m.counterfactual_json)) : null));
          paintMistakes();
        },
      },
      h("td", { class: "act-time" }, m.created_at ? fmtTime(m.created_at) : "—"),
      h("td", {}, h("strong", {}, m.symbol || "—")),
      h("td", {}, m.horizon || "—"),
      h("td", {}, badge(m.mistake_class || "—", m.mistake_class === "SYSTEM_DEFECT" ? "neg" : m.mistake_class === "BAD_LUCK" ? "info" : "warn")),
      h("td", {}, m.verdict || "—"),
      h("td", {}, sourceBadge(m.data_source)),
      h("td", {}, m.classifier_confidence != null ? fmtNum(m.classifier_confidence) : "—"),
      h("td", {}, String(m.repeat_count ?? 1))),
      "No mistake ledger entries recorded yet.",
    );
    bodyHost.replaceChildren(h("div", { class: "act-split" }, panel("Mistake Ledger", listEl), panel("Mistake Detail", detailHost)));
  };

  const paintLessons = () => {
    const q = S.q.trim().toLowerCase();
    const rows = lessons.filter((l) => !q || `${l.symbol || ""} ${l.pattern_key || ""} ${l.state || ""} ${l.lesson_text || ""} ${l.data_source || ""}`.toLowerCase().includes(q));
    const listEl = h("div", { style: "display:grid;gap:8px" },
      h("p", { class: "act-note-box", role: "note" },
        "Advisory only: active lessons are untrusted advisory notes only and must never be treated as current evidence, trade approval, or paper authorization."),
      paintRowTable(
        "Advisory lessons",
        ["State", "Pattern", "Symbol / Horizon", "Sample", "Trials", "Expires", "Source"],
        rows,
        (l) => h("tr", {
          class: "act-row",
          "aria-selected": String(S.learningSelectedId) === `l-${l.id}` ? "true" : null,
          onclick: () => {
            S.learningSelectedId = `l-${l.id}`;
            detailHost.replaceChildren(
              h("div", { class: "act-sec" },
                h("div", { class: "act-row-head" },
                  h("strong", {}, l.pattern_key || `Lesson #${l.id}`),
                  badge(l.state || "—", l.state === "ACTIVE" ? "info" : l.state === "VALIDATED" ? "pos" : "warn"),
                  sourceBadge(l.data_source)),
                h("p", { class: "act-note-box" }, "Untrusted advisory note only — zero execution authority."),
                h("p", { style: "margin:0;font-size:12px;line-height:1.4" }, l.lesson_text || "—"),
                h("dl", { class: "act-kv" },
                  h("dt", {}, "Symbol"), h("dd", {}, l.symbol || "ALL"),
                  h("dt", {}, "Horizon"), h("dd", {}, l.horizon || "—"),
                  h("dt", {}, "Sample Size"), h("dd", {}, String(l.sample_size ?? 0)),
                  h("dt", {}, "Trial Count"), h("dd", {}, String(l.trial_count ?? 0)),
                  h("dt", {}, "Expires"), h("dd", {}, l.expires_at ? fmtTime(l.expires_at) : "—"),
                  h("dt", {}, "Validated"), h("dd", {}, l.validated_at ? fmtTime(l.validated_at) : "—"),
                  h("dt", {}, "Retire Reason"), h("dd", {}, l.retire_reason || "—")),
                h("h3", {}, "Validation Stats"),
                h("pre", { class: "act-pre" }, fmtJson(l.validation_stats ?? l.validation_stats_json))));
            paintLessons();
          },
        },
        h("td", {}, badge(l.state || "—", l.state === "ACTIVE" ? "info" : l.state === "VALIDATED" ? "pos" : l.state === "RETIRED" || l.state === "EXPIRED" ? "neg" : "warn")),
        h("td", {}, l.pattern_key || "—"),
        h("td", {}, `${l.symbol || "ALL"} / ${l.horizon || "—"}`),
        h("td", {}, String(l.sample_size ?? 0)),
        h("td", {}, String(l.trial_count ?? 0)),
        h("td", { class: "act-time" }, l.expires_at ? fmtTime(l.expires_at) : "—"),
        h("td", {}, sourceBadge(l.data_source))),
        "No advisory lessons recorded yet.",
      ));
    bodyHost.replaceChildren(h("div", { class: "act-split" }, panel("Lessons (Untrusted Advisory Notes)", listEl), panel("Lesson Detail", detailHost)));
  };

  const paintControls = () => {
    const q = S.q.trim().toLowerCase();
    const rows = controls.filter((c) => !q || `${c.control_type || ""} ${c.scope_key || ""} ${c.strategy_id || ""} ${c.regime || ""} ${c.reason || ""}`.toLowerCase().includes(q));
    const listEl = paintRowTable(
      "Cautionary auto-controls",
      ["Type", "Scope", "Status", "Multiplier", "Expires", "Reason", "Action"],
      rows,
      (c) => {
        const isActive = Boolean(c.active);
        const disableBtn = isActive
          ? h("button", {
              type: "button",
              class: "act-btn",
              dataset: { testid: `disable-control-${c.id}` },
              onclick: (e) => {
                e.stopPropagation();
                postAction(
                  `/api/learning/controls/${encodeURIComponent(c.id)}/disable`,
                  { reason: "Disabled by operator in Activity > Learning" },
                  () => `Control #${c.id} (${c.control_type}) disabled and audited.`,
                );
              },
            }, "Disable")
          : h("span", { class: "act-muted" }, c.disabled_at ? `Off ${fmtTime(c.disabled_at)}` : "Inactive");
        return h("tr", {
          class: "act-row",
          "aria-selected": String(S.learningSelectedId) === `c-${c.id}` ? "true" : null,
          onclick: () => {
            S.learningSelectedId = `c-${c.id}`;
            detailHost.replaceChildren(
              h("div", { class: "act-sec" },
                h("div", { class: "act-row-head" },
                  h("strong", {}, `${c.control_type} · #${c.id}`),
                  badge(isActive ? "ACTIVE" : "DISABLED", isActive ? "warn" : "info"),
                  sourceBadge(c.data_source || "SHADOW")),
                h("dl", { class: "act-kv" },
                  h("dt", {}, "Scope Key"), h("dd", {}, c.scope_key || "—"),
                  h("dt", {}, "Strategy ID"), h("dd", {}, c.strategy_id || "—"),
                  h("dt", {}, "Regime"), h("dd", {}, c.regime || "—"),
                  h("dt", {}, "Multiplier"), h("dd", {}, c.multiplier != null ? fmtNum(c.multiplier) : "—"),
                  h("dt", {}, "Created"), h("dd", {}, c.created_at ? fmtTime(c.created_at) : "—"),
                  h("dt", {}, "Expires"), h("dd", {}, c.expires_at ? fmtTime(c.expires_at) : "—"),
                  h("dt", {}, "Reason"), h("dd", {}, c.reason || "—"),
                  h("dt", {}, "Disabled By"), h("dd", {}, c.disabled_by || "—")),
                h("h3", {}, "Trigger Metric"),
                h("pre", { class: "act-pre" }, fmtJson(c.trigger_metric ?? c.trigger_metric_json))));
            paintControls();
          },
        },
        h("td", {}, badge(c.control_type || "—", "warn")),
        h("td", {}, c.scope_key || "—"),
        h("td", {}, badge(isActive ? "ACTIVE" : "OFF", isActive ? "warn" : "info")),
        h("td", {}, c.multiplier != null ? fmtNum(c.multiplier) : "—"),
        h("td", { class: "act-time" }, c.expires_at ? fmtTime(c.expires_at) : "—"),
        h("td", { class: "act-summary", title: c.reason || "" }, c.reason || "—"),
        h("td", {}, disableBtn));
      },
      "No cautionary controls recorded.",
    );
    bodyHost.replaceChildren(h("div", { class: "act-split" }, panel("Cautionary Controls (Tightening Only)", listEl), panel("Control Detail", detailHost)));
  };

  const paintCritic = () => {
    const q = S.q.trim().toLowerCase();
    const filt = (arr) => arr.filter((r) => !q || `${r.symbol || ""} ${r.horizon || ""} ${r.exit_reason || ""} ${r.regime || ""}`.toLowerCase().includes(q));
    const pRows = filt(paperTrades);
    const sRows = filt(shadowCandidates);

    const summaryBar = (label, src, stats) => h("div", { class: "act-critic-stats" },
      sourceBadge(src),
      h("strong", {}, label),
      h("span", { class: "act-muted" }, `Count: ${stats.count ?? 0}`),
      h("span", { class: "act-muted" }, `Avg Net R: ${stats.avg_net_r != null ? fmtNum(stats.avg_net_r) : "—"}`),
      h("span", { class: "act-muted" }, `Avg Slippage Δ (bps): ${stats.avg_slippage_delta_bps != null ? fmtNum(stats.avg_slippage_delta_bps) : "—"}`));

    const makeCriticTable = (label, src, rows, emptyText) => paintRowTable(
      label,
      ["Time", "Symbol", "Horizon", "Source", "Net R", "MFE / MAE %", "Slippage Δ", "Exit"],
      rows,
      (r) => h("tr", { class: "act-row" },
        h("td", { class: "act-time" }, r.created_at ? fmtTime(r.created_at) : "—"),
        h("td", {}, h("strong", {}, r.symbol || "—")),
        h("td", {}, r.horizon || "—"),
        h("td", {}, sourceBadge(r.data_source || src)),
        h("td", {}, r.net_r != null ? fmtNum(r.net_r) : "—"),
        h("td", {}, `${r.mfe_pct != null ? fmtNum(r.mfe_pct) : "—"} / ${r.mae_pct != null ? fmtNum(r.mae_pct) : "—"}`),
        h("td", {}, r.slippage_delta_bps != null ? `${fmtNum(r.slippage_delta_bps)} bps` : "—"),
        h("td", { class: "act-summary" }, r.exit_reason || "—")),
      emptyText,
    );

    bodyHost.replaceChildren(
      h("p", { class: "act-note-box", role: "note" },
        "Provenance separation enforced: PAPER trades and SHADOW candidates are displayed in separate sections and never aggregated into one figure."),
      h("div", { class: "act-critic-grid" },
        panel("Paper Trades (PAPER)", h("div", { style: "display:grid;gap:8px" },
          summaryBar("Paper Trades Summary", "PAPER", paperSum),
          makeCriticTable("Critic journal paper trades", "PAPER", pRows, "No closed PAPER trade critic reviews yet."))),
        panel("Shadow Candidates (SHADOW)", h("div", { style: "display:grid;gap:8px" },
          summaryBar("Shadow Candidates Summary", "SHADOW", shadowSum),
          makeCriticTable("Critic journal shadow candidates", "SHADOW", sRows, "No SHADOW candidate critic reviews yet.")))));
  };

  const paintProposals = () => {
    const q = S.q.trim().toLowerCase();
    const rows = proposals.filter((p) => !q || `${p.strategy_id || ""} ${p.candidate_version || ""} ${p.parameter_name || ""} ${p.validation_outcome || ""} ${p.status || ""}`.toLowerCase().includes(q));
    const paintPropDetail = (p) => {
      const outcome = p.validation_outcome || "UNVALIDATED";
      const diff = p.parameter_diff || { parameter: p.parameter_name, old: p.old_value, new: p.new_value };
      const canApprove = outcome === "ACCEPT_FOR_REVIEW" && !["APPROVED", "REJECTED"].includes(String(p.status || "").toUpperCase());
      const canReject = !["APPROVED", "REJECTED"].includes(String(p.status || "").toUpperCase());
      const noteInput = h("input", {
        type: "text",
        id: `prop-note-${p.id}`,
        placeholder: "Operator review note (audited)",
        "aria-label": "Operator review note",
        style: "min-width:220px;flex:1 1 200px",
      });
      detailHost.replaceChildren(
        h("div", { class: "act-sec" },
          h("div", { class: "act-row-head" },
            h("strong", {}, `${p.strategy_id} · ${p.parent_version} → ${p.candidate_version}`),
            sourceBadge(p.data_source),
            badge(outcome, VAL_TONE[outcome] || "warn")),
          h("p", { class: "act-note-box", role: "note" },
            "Promotes to MONITOR only (not paper-authorized). Human approval required; never modifies live strategy_book."),
          h("dl", { class: "act-kv" },
            h("dt", {}, "Proposal Status"), h("dd", {}, badge(p.status || "—", p.status === "APPROVED" ? "pos" : p.status === "REJECTED" ? "neg" : "info")),
            h("dt", {}, "Parameter Diff"), h("dd", { class: "act-mono" }, `${diff.parameter || p.parameter_name}: ${fmtVal(diff.old)} → ${fmtVal(diff.new)}`),
            h("dt", {}, "Trial Count"), h("dd", {}, `${p.trial_count ?? 0} (trial #${p.trial_number ?? "—"})`),
            h("dt", {}, "Validation Outcome"), h("dd", {}, badge(outcome, VAL_TONE[outcome] || "warn")),
            h("dt", {}, "Hypothesis"), h("dd", {}, p.hypothesis || "—"),
            h("dt", {}, "Expected Improvement"), h("dd", {}, p.expected_improvement || "—"),
            h("dt", {}, "Evidence IDs"), h("dd", {}, (p.evidence_ids || []).join(", ") || "—"),
            h("dt", {}, "Decided By"), h("dd", {}, p.decided_by ? `${p.decided_by} · ${p.decision_note || ""}` : "Pending")),
          h("div", { class: "act-form", style: "margin-top:6px" },
            h("label", { for: `prop-note-${p.id}`, class: "act-muted" }, "Review note"),
            noteInput,
            h("button", {
              type: "button",
              class: "act-btn primary",
              disabled: canApprove ? null : "",
              title: canApprove ? "Promotes to MONITOR only (not paper-authorized)" : `Requires ACCEPT_FOR_REVIEW and pending status (current: ${outcome} / ${p.status})`,
              dataset: { testid: `approve-proposal-${p.id}` },
              onclick: () => postAction(
                `/api/learning/proposals/${encodeURIComponent(p.id)}/approve`,
                { approver: "operator", note: noteInput.value.trim() },
                () => `Proposal #${p.id} approved to MONITOR only (not paper-authorized).`,
              ),
            }, "Approve to MONITOR"),
            h("button", {
              type: "button",
              class: "act-btn danger",
              disabled: canReject ? null : "",
              dataset: { testid: `reject-proposal-${p.id}` },
              onclick: () => postAction(
                `/api/learning/proposals/${encodeURIComponent(p.id)}/reject`,
                { approver: "operator", note: noteInput.value.trim() },
                () => `Proposal #${p.id} rejected and audited.`,
              ),
            }, "Reject")),
          p.validation?.report ? h("h3", {}, "Validation Report") : null,
          p.validation?.report ? h("pre", { class: "act-pre" }, fmtJson(p.validation.report)) : null));
    };

    const listEl = h("div", { style: "display:grid;gap:8px" },
      h("p", { class: "act-note-box", role: "note" },
        "Approve promotes candidates strictly to MONITOR only (not paper-authorized)."),
      paintRowTable(
        "Evolution proposals",
        ["Strategy / Ver", "Diff", "Trials", "Validation", "Source", "Status"],
        rows,
        (p) => {
          const outcome = p.validation_outcome || "UNVALIDATED";
          const diff = p.parameter_diff || { parameter: p.parameter_name, old: p.old_value, new: p.new_value };
          return h("tr", {
            class: "act-row",
            "aria-selected": String(S.learningSelectedId) === `p-${p.id}` ? "true" : null,
            onclick: () => { S.learningSelectedId = `p-${p.id}`; paintPropDetail(p); paintProposals(); },
          },
          h("td", {}, `${p.strategy_id} `, h("span", { class: "act-muted" }, `${p.parent_version}→${p.candidate_version}`)),
          h("td", { class: "act-mono" }, `${diff.parameter}: ${fmtVal(diff.old)} → ${fmtVal(diff.new)}`),
          h("td", {}, String(p.trial_count ?? 0)),
          h("td", {}, badge(outcome, VAL_TONE[outcome] || "warn")),
          h("td", {}, sourceBadge(p.data_source)),
          h("td", {}, badge(p.status || "—", p.status === "APPROVED" ? "pos" : p.status === "REJECTED" ? "neg" : "info")));
        },
        "No learning proposals in queue yet.",
      ));
    bodyHost.replaceChildren(h("div", { class: "act-split" }, panel("Proposals (MONITOR-Only Promotion)", listEl), panel("Proposal Detail & Review", detailHost)));
  };

  const paintBugs = () => {
    const q = S.q.trim().toLowerCase();
    const rows = bugs.filter((b) => !q || `${b.symbol || ""} ${b.file_hint || ""} ${b.summary || ""} ${b.status || ""}`.toLowerCase().includes(q));
    const listEl = paintRowTable(
      "System defect bug list",
      ["ID", "Status", "Symbol", "File Hint", "Summary", "Source", "Created"],
      rows,
      (b) => h("tr", {
        class: "act-row",
        "aria-selected": String(S.learningSelectedId) === `b-${b.id}` ? "true" : null,
        onclick: () => {
          S.learningSelectedId = `b-${b.id}`;
          detailHost.replaceChildren(
            h("div", { class: "act-sec" },
              h("div", { class: "act-row-head" },
                h("strong", {}, `Bug #${b.id}`),
                badge(b.status || "OPEN", b.status === "OPEN" ? "neg" : "pos"),
                sourceBadge(b.data_source || "SHADOW")),
              h("dl", { class: "act-kv" },
                h("dt", {}, "Mistake ID"), h("dd", {}, String(b.mistake_id ?? "—")),
                h("dt", {}, "Symbol"), h("dd", {}, b.symbol || "—"),
                h("dt", {}, "File Hint"), h("dd", { class: "act-mono" }, b.file_hint || "—"),
                h("dt", {}, "Summary"), h("dd", {}, b.summary || "—"),
                h("dt", {}, "Created"), h("dd", {}, b.created_at ? fmtTime(b.created_at) : "—")),
              h("h3", {}, "Evidence"),
              h("pre", { class: "act-pre" }, fmtJson(b.evidence ?? b.evidence_json))));
          paintBugs();
        },
      },
      h("td", {}, `#${b.id}`),
      h("td", {}, badge(b.status || "OPEN", b.status === "OPEN" ? "neg" : "pos")),
      h("td", {}, b.symbol || "—"),
      h("td", { class: "act-mono" }, b.file_hint || "—"),
      h("td", { class: "act-summary", title: b.summary || "" }, b.summary || "—"),
      h("td", {}, sourceBadge(b.data_source || "SHADOW")),
      h("td", { class: "act-time" }, b.created_at ? fmtTime(b.created_at) : "—")),
      "No system defect bugs recorded.",
    );
    bodyHost.replaceChildren(h("div", { class: "act-split" }, panel("System Defect Bug List", listEl), panel("Bug Detail", detailHost)));
  };

  const paintBody = () => {
    detailHost.replaceChildren(stateMsg("empty", "Select a row to inspect full details, provenance, and evidence."));
    if (S.learningTab === "lessons") paintLessons();
    else if (S.learningTab === "controls") paintControls();
    else if (S.learningTab === "critic") paintCritic();
    else if (S.learningTab === "proposals") paintProposals();
    else if (S.learningTab === "bugs") paintBugs();
    else paintMistakes();
  };

  host.replaceChildren(banner, subTabs, statusMsg, bodyHost);
  paintBody();
}

function renderHoldsSection(host, holdsData, risksData) {
  const holdIssuer = h("input", { id: "act-hold-issuer", type: "text", placeholder: "Issuer symbol (e.g. INFY)", required: true });
  const holdReason = h("input", { id: "act-hold-reason", type: "text", placeholder: "Compliance hold reason", required: true, style: "min-width:220px" });
  const holdMsg = h("span", { class: "act-muted", role: "status" });
  const holdForm = h("form", {
    class: "act-form",
    onsubmit: async (e) => {
      e.preventDefault();
      try {
        const res = await fetch("/api/intelligence/holds", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ identifier: holdIssuer.value.trim(), reason: holdReason.value.trim() }) });
        const j = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(typeof j.detail === "string" ? j.detail : "Hold refused");
        holdMsg.textContent = `Hold recorded for ${holdIssuer.value.trim()}.`;
        holdIssuer.value = ""; holdReason.value = "";
        render(root);
      } catch (err) { holdMsg.textContent = err.message; }
    },
  }, holdIssuer, holdReason, h("button", { type: "submit", class: "act-btn primary" }, "Add Compliance Hold"), holdMsg);

  host.replaceChildren(
    panel("News Risks (Confirmed & Unverified — AI Cannot Clear Confirmed Critical)", h("div", { class: "gp-news" },
      risksData.length ? newsRiskTable(risksData) : stateMsg("empty", "No news risks recorded."),
      h("p", { class: "act-muted", style: "margin-top:8px" }, "AI cannot clear a confirmed critical risk."))),
    panel("Issuer-Wide Compliance Holds", h("div", { style: "display:grid;gap:10px" },
      holdForm,
      table([
        { key: "issuer", label: "Issuer" },
        { key: "reason", label: "Reason", render: (x) => `⛔ ${x.reason}` },
        { key: "created_at", label: "Since", render: (x) => fmtTime(x.created_at) },
      ], holdsData.holds || [], { empty: "No active issuer compliance holds." }))),
    panel("Investor Gate Blocks (Latest Verdict Not PASS)", table([
      { key: "symbol", label: "Symbol" },
      { key: "verdict", label: "Verdict", render: (x) => badge(x.verdict, x.verdict === "HOLD" ? "warn" : "neg") },
      { key: "data_state", label: "Data" },
      { key: "reasons", label: "Why blocked & resolution", render: (x) => (x.reasons || []).join("; ") || "not recorded" },
      { key: "evaluated_at", label: "Evaluated", render: (x) => fmtTime(x.evaluated_at) },
    ], holdsData.gate_blocks || [], { empty: "No Investor Gate blocks recorded." })));
}

const REF_CATEGORIES = [
  ["announcement", "Corporate announcements"],
  ["results", "Financial results"],
  ["rating", "Credit ratings"],
  ["governance", "Governance and regulatory"],
  ["contracts", "Government contracts"],
  ["deals", "Bulk and block deals"],
  ["insider", "Promoter / director disclosures"],
  ["institutional", "Institutional ownership"],
  ["promoter", "Promoter holdings and pledges"],
  ["acquisition", "Acquisitions and mergers"],
  ["earnings_call", "Earnings calls"],
  ["earnings_surprise", "Earnings surprises"],
  ["expansion", "Business outlook and expansion"],
  ["legal", "Court and regulatory records"],
  ["sector", "Sector developments"],
  ["macro", "Global economic developments"],
  ["news", "Company news"],
];

function attestationForm() {
  const sym = h("input", { id: "att-sym", type: "text", placeholder: "Symbol (e.g. INFY)", required: true });
  const category = h("select", { id: "att-category", "aria-label": "Reference category", required: true },
    REF_CATEGORIES.map(([v, label]) => h("option", { value: v, selected: v === "announcement" ? "" : null }, label)));
  const title = h("input", { id: "att-title", type: "text", placeholder: "Public filing / reference title", required: true });
  const url = h("input", { id: "att-url", type: "url", placeholder: "https://...", required: true });
  const publicAuthorized = h("input", { id: "att-public-authorized", type: "checkbox" });
  const msg = h("span", { class: "act-muted", role: "status" });
  return h("details", { class: "act-details", id: "act-attestation" },
    h("summary", {}, "Public Reference Attestation Form (Manual — Outside Automated Analysis)"),
    h("form", {
      class: "act-form",
      onsubmit: async (e) => {
        e.preventDefault();
        try {
          const res = await fetch("/api/intelligence/references", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              symbol: sym.value.trim(),
              category: category.value || "announcement",
              title: title.value.trim(),
              url: url.value.trim(),
              public_authorized: publicAuthorized.checked,
            }),
          });
          const j = await res.json().catch(() => ({}));
          if (!res.ok) throw new Error(typeof j.detail === "string" ? j.detail : "Attestation rejected");
          msg.textContent = j.status === "QUARANTINED"
            ? "Unconfirmed reference quarantined (compliance hold placed)."
            : j.status === "DISCARDED"
              ? "Unconfirmed reference discarded."
              : j.status === "UNCHANGED"
                ? "Reference already recorded."
                : "Reference recorded.";
          sym.value = ""; title.value = ""; url.value = ""; publicAuthorized.checked = false;
        } catch (err) { msg.textContent = err.message; }
      },
    },
    sym,
    category,
    title,
    url,
    h("label", { for: "att-public-authorized", class: "act-muted", style: "display:inline-flex;align-items:center;gap:4px" },
      publicAuthorized,
      "I confirm this is public and authorized (unchecked submissions are quarantined)"),
    h("button", { type: "submit", class: "act-btn primary" }, "Record reference"),
    msg));
}

async function render(host) {
  if (!host) return;
  const bar = h("div", { class: "act-bar" });
  const chips = h("div", { class: "act-chips", role: "group", "aria-label": "Activity filters" },
    FILTERS.map(([id, label]) => h("button", {
      type: "button",
      class: `act-chip ${id === "holds-blocks" ? "holds" : ""}`,
      dataset: { testid: `act-filter-${id}` },
      "aria-pressed": String(S.filter === id),
      onclick: () => { S.filter = id; S.selectedId = null; history.replaceState(null, "", `#activity/${id}`); render(host); },
    }, label)));

  const search = h("input", { type: "search", id: "act-search", placeholder: "Search symbol, event, reason", "aria-label": "Search activity", value: S.q, oninput: (e) => { S.q = e.target.value; paintMaster(); } });
  const sortSel = h("select", { id: "act-sort", "aria-label": "Sort order", onchange: (e) => { S.sort = e.target.value; paintMaster(); } },
    [["timeline", "Sort: Timeline (newest)"], ["symbol", "Sort: Symbol A–Z"], ["severity", "Sort: Severity"]].map(([v, l]) => h("option", { value: v, selected: S.sort === v ? "" : null }, l)));
  const updTag = updatedTag(null, { label: "Updated", testid: "activity-last-updated", style: "margin-left:auto" });
  bar.append(chips, h("div", { class: "act-controls" }, search, sortSel, updTag));

  const mainHost = h("div", { style: "display:grid;gap:var(--gap)" }, stateMsg("loading", "Loading activity…"));
  host.replaceChildren(bar, mainHost);

  const fetched = await fetchForFilter();
  if (fetched.error) { mainHost.replaceChildren(stateMsg("error", `Activity unavailable: ${fetched.error}`)); return; }
  const nowTs = Date.now();
  updTag.setAttribute("datetime", new Date(nowTs).toISOString());
  updTag.title = `Updated: ${new Date(nowTs).toLocaleString("en-IN", { hour12: false, timeZone: "Asia/Kolkata" })} IST`;
  updTag.textContent = fmtUpdated(nowTs, "Updated");
  if (S.filter === "news-risks") { mainHost.replaceChildren(panel("News Risks", fetched.rawTable)); return; }
  if (S.filter === "holds-blocks") { renderHoldsSection(mainHost, fetched.holdsData, fetched.risksData); return; }
  if (S.filter === "learning") { renderLearningSection(mainHost, fetched.learning, () => render(host)); return; }

  S.items = fetched.items || [];
  const listHost = h("div", { class: "act-list-wrap" });
  const detailHost = h("div", {}, stateMsg("empty", "Select an item to inspect full details, evidence, and reasons."));
  mainHost.replaceChildren(
    h("div", { class: "act-split" },
      panel(`${FILTERS.find(([id]) => id === S.filter)?.[1] || "Activity"}`, listHost),
      panel("Detail", detailHost)),
    S.filter === "audit" ? attestationForm() : "");

  const paintDetail = async (item) => {
    if (S.filter === "decisions") { await renderDecisionDetail(detailHost, item.id); return; }
    const ackBtn = item.raw?.kind === "of" && !item.raw.acknowledged
      ? h("button", { type: "button", class: "act-btn primary", onclick: async () => {
          await fetch(`/api/order-flow/alerts/${encodeURIComponent(item.raw.id)}/ack`, { method: "POST" });
          render(host);
        } }, "Acknowledge alert")
      : null;
    detailHost.replaceChildren(
      h("div", { class: "act-sec" },
        h("div", { style: "display:flex;gap:8px;align-items:center;flex-wrap:wrap" },
          h("strong", {}, item.title || "Record"), badge(item.status || "—", item.severity >= 3 ? "neg" : item.severity === 2 ? "warn" : "info"), ackBtn),
        h("dl", { class: "act-kv" },
          h("dt", {}, "Symbol / Scope"), h("dd", {}, item.symbol || "—"),
          h("dt", {}, "Timestamp"), h("dd", {}, item.ts ? fmtTime(item.ts) : "—"),
          h("dt", {}, "Summary"), h("dd", {}, item.subtitle || "—")),
        h("p", { class: "act-muted" }, "Alerts and audit records are strictly informational and never execute trades.")));
  };

  const paintMaster = () => {
    const rows = sortedItems(S.items);
    if (!rows.length) { listHost.replaceChildren(stateMsg("empty", S.items.length ? "No records match your search." : `No ${S.filter.replaceAll("-", " ")} records yet.`)); return; }
    const hideItem = S.filter === "decisions";
    const headers = hideItem ? ["Time", "Symbol", "Status", "Summary"] : ["Time", "Symbol", "Item", "Status", "Summary"];
    listHost.replaceChildren(
      h("p", { class: "act-scroll-hint" }, "Scroll horizontally to view all columns →"),
      h("table", { class: hideItem ? "ws-table act-table act-table-4col" : "ws-table act-table" },
        h("thead", {}, h("tr", {}, headers.map((t) => h("th", { scope: "col" }, t)))),
        h("tbody", {}, rows.map((it) => h("tr", {
          class: "act-row",
          "aria-selected": S.selectedId === it.id ? "true" : null,
          onclick: () => { S.selectedId = it.id; paintMaster(); paintDetail(it); },
        },
          h("td", { class: "act-time" }, it.ts ? fmtTime(it.ts) : "—"),
          h("td", {}, h("button", { type: "button", class: "act-link", onclick: (e) => { e.stopPropagation(); S.selectedId = it.id; paintMaster(); paintDetail(it); } }, it.symbol || "—")),
          hideItem ? null : h("td", {}, it.title || "—"),
          hideItem && it.status === "HOLD"
            ? h("td", { title: HOLD_TIP }, badge("HOLD OFF", "warn"), h("div", { class: "act-muted", style: "font-size:10px;margin-top:2px" }, "No entry"))
            : h("td", {}, badge(it.status || "—", it.severity >= 3 ? "neg" : it.severity === 2 ? "warn" : "")),
          h("td", { class: "act-summary", title: it.subtitle || "" }, it.subtitle || "—"))))));
  };
  paintMaster();
}

onView("activity", (el) => {
  root = el;
  S.filter = resolveFilter();
  return render(el);
});
poll("activity", () => {
  if (root && document.documentElement.dataset.nexusWorkspace === "activity" && !S.selectedId && !document.activeElement?.closest?.("#ws-activity input, #ws-activity select")) {
    render(root);
  }
}, 30000, ["activity", "decisions"]);
