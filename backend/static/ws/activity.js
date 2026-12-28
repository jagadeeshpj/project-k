import { h, panel, table, badge, stateMsg, subview, onView, poll, safeRead, fmtTime, fmtUpdated, updatedTag, fmtMoney, fmtNum, selectSymbol } from "/assets/ws/ui.js";
import { mountGatePanel, newsRiskTable } from "/assets/ws/gate-panel.js";

// Unified ACTIVITY & AUDIT workspace (#activity; keeps #decisions/* compatibility routes intact).
// Master-detail layout with 7 filters: Decisions | Alerts | News Risks | Trades | Sessions | Audit | Holds & Blocks.
// Timeline is a sort option (NOT a tab). Alerts never execute trades. Audit records are immutable.

const FILTERS = [
  ["decisions", "Decisions"],
  ["alerts", "Alerts"],
  ["news-risks", "News Risks"],
  ["trades", "Trades"],
  ["sessions", "Sessions"],
  ["audit", "Audit"],
  ["holds-blocks", "Holds & Blocks"],
];
const ALIAS = { all: "decisions", timeline: "decisions", holds: "holds-blocks" };
const LOOK = { BUY: "pos", SELL: "neg", HOLD: "warn", WAIT: "info", REJECT: "neg", INCOMPLETE: "warn" };

let root = null;
const S = {
  filter: "decisions",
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
  return r.reason || crit?.reasons?.join("; ") || (r.reports || []).find((x) => x.verdict !== "BUY" && x.rationale)?.rationale || "not recorded";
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
    for (const o of pRes.data?.rejected_orders || []) items.push({ id: `r-${o.id}`, ts: o.created_at || Date.now() / 1000, symbol: o.symbol, title: `REJECTED ${o.side} ${o.quantity}`, status: "REJECTED", subtitle: o.reason, severity: 3, raw: o });
    for (const x of (jRes.data || []).slice(-30)) items.push({ id: `j-${x.record_id || Math.random()}`, ts: Date.parse(x.date) / 1000 || 0, symbol: x.symbol, title: `${x.record_type} ${x.side}`, status: x.outcome || "RECORD", subtitle: x.net_pnl_paise != null ? `Net ${fmtMoney(paise(x.net_pnl_paise))}` : (x.trade_reason || ""), severity: 1, raw: x });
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
  // holds-blocks
  const [hRes, nrRes] = await Promise.all([safeRead("decision-centre/holds"), safeRead("news/risks?state=all")]);
  if (hRes.error) return { error: hRes.error };
  return { holdsData: hRes.data, risksData: nrRes.data?.risks || [], items: [] };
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
