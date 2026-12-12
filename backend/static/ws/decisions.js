import { h, panel, badge, stateMsg, tabs, subview, onView, poll, safeRead, fmtTime, selectSymbol } from "/assets/ws/ui.js";
import { mountGatePanel, newsRiskTable } from "/assets/ws/gate-panel.js";

const TYPES = ["BUY", "SELL", "HOLD", "WAIT", "REJECT", "INCOMPLETE"];
const LOOK = { BUY: ["pos", "\u25B2"], SELL: ["neg", "\u25BC"], HOLD: ["warn", "\u25A0"], WAIT: ["info", "\u25F7"], REJECT: ["neg", "\u2715"], INCOMPLETE: ["warn", "\u2026"] };
const NR = "not recorded";
const S = { rows: [], type: "", symbol: "", selected: null };

const decisionBadge = a => { const [k, g] = LOOK[a] || ["", "?"]; return badge(`${g} ${a}`, k); };
const critical = r => r.reports.find(x => x.agent === "Critical Review" && x.gate)?.gate;
const gateOf = r => critical(r)?.verdict;
const reasonOf = r => r.reason || critical(r)?.reasons?.join("; ") || r.reports.find(x => x.verdict !== "BUY" && x.rationale)?.rationale || NR;
const list = (title, items, none) => h("div", { class: "dc-sec" }, h("h3", {}, title), items.length ? h("ul", {}, items.map(i => h("li", {}, i))) : h("p", { class: "dc-none" }, none));
const kv = pairs => h("dl", { class: "dc-kv" }, pairs.map(([k, v]) => h("div", {}, h("dt", {}, k), h("dd", {}, v ?? NR))));

function filtered() {
  const q = S.symbol.trim().toUpperCase();
  return S.rows.filter(r => (!S.type || r.action === S.type) && (!q || r.symbol.toUpperCase().includes(q)));
}

function picker(rows, render) {
  return h("table", { class: "ws-table dc-table" },
    h("thead", {}, h("tr", {}, ["Time", "Symbol", "Decision", "Score / rating", "Gate", "Reason"].map(t => h("th", { scope: "col" }, t)))),
    h("tbody", {}, rows.map(r => h("tr", { "aria-selected": S.selected === r.id ? "true" : null },
      h("td", {}, h("button", { class: "dc-link", type: "button", onclick: () => { S.selected = r.id; render(); } }, fmtTime(r.created_at))),
      h("td", {}, r.symbol), h("td", {}, decisionBadge(r.action)),
      h("td", { class: "num" }, `${r.score ?? NR}${r.rating != null ? ` / ${r.rating}` : ""}`),
      h("td", {}, gateOf(r) || NR), h("td", { class: "dc-reason" }, reasonOf(r))))));
}

function filters(render) {
  const sel = h("select", { id: "dc-type", "aria-label": "Decision type", onchange: e => { S.type = e.target.value; render(); } },
    h("option", { value: "" }, "All decisions"), TYPES.map(t => h("option", { value: t, selected: S.type === t }, t)));
  const inp = h("input", { id: "dc-sym", type: "search", placeholder: "Filter symbol", "aria-label": "Filter by symbol", value: S.symbol,
    oninput: e => { S.symbol = e.target.value; render(true); } });
  return h("div", { class: "dc-filters" }, sel, inp);
}

async function detail(box, row) {
  box.replaceChildren(stateMsg("loading", "Loading decision..."));
  const { data: d, error } = await safeRead(`workstation/decision/${row.id}`);
  if (error) return box.replaceChildren(stateMsg("error", `Decision detail unavailable: ${error}`));
  const gate = h("div", {}), newsBox = h("div", {});
  const opp = d.opportunity, cd = d.candidate_details || {}, order = d.order;
  const objections = d.reports.flatMap(r => (r.objections || []).filter(Boolean).map(o => `${r.agent}: ${o}`));
  const links = (opp?.evidence_links || []).filter(l => /^https:\/\//.test(l.ref));
  const history = S.rows.filter(r => r.symbol === d.symbol && r.id !== d.id);
  box.replaceChildren(
    h("div", { class: "dc-head" }, h("strong", {}, `${d.symbol}${d.name ? ` \u00B7 ${d.name}` : ""}`), decisionBadge(d.action),
      h("span", { class: "dc-none" }, `score ${d.score ?? NR} \u00B7 ${fmtTime(d.created_at)}`),
      h("button", { class: "dc-link", type: "button", onclick: () => selectSymbol(d.symbol) }, "Open in terminal")),
    h("div", { class: "dc-sec" }, h("h3", {}, "Specialist reviews"), d.reports.length ? h("table", { class: "ws-table" },
      h("thead", {}, h("tr", {}, ["Specialist", "Verdict", "Rationale", "Source"].map(t => h("th", { scope: "col" }, t)))),
      h("tbody", {}, d.reports.map(r => h("tr", {}, h("td", {}, r.agent), h("td", {}, badge(r.verdict, r.verdict === "BUY" ? "pos" : "warn")),
        h("td", { class: "dc-reason" }, r.rationale || NR), h("td", { class: "dc-reason" }, r.source || NR))))) : h("p", { class: "dc-none" }, "No specialist reviews recorded.")),
    h("div", { class: "dc-sec" }, h("h3", {}, "Evidence"),
      kv([["Available", cd.evidence_available?.join(", ")], ["Missing", cd.evidence_missing?.length ? cd.evidence_missing.join(", ") : cd.evidence_missing ? "none" : null]]),
      links.length ? h("ul", {}, links.map(l => h("li", {}, h("a", { href: l.ref, target: "_blank", rel: "noopener noreferrer" }, l.ref), ` (published ${l.published_at ? fmtTime(l.published_at) : NR})`))) : h("p", { class: "dc-none" }, "Evidence links: " + NR)),
    h("div", { class: "dc-sec" }, h("h3", {}, "News influence"), newsBox),
    h("div", { class: "dc-sec" }, h("h3", {}, "Risk checks"),
      kv([["Outcome code", cd.reason_code], ["Investor gate at decision", critical(d) ? `${critical(d).verdict}${critical(d).reasons?.length ? `: ${critical(d).reasons.join("; ")}` : ""}` : null],
          ["Candidate state", opp?.state], ["Reason", opp?.reason]])),
    h("div", { class: "dc-sec" }, h("h3", {}, "Entry conditions"),
      kv([["Strategy", opp?.strategy], ["Paper order", order ? `${order.side} ${order.quantity} @ ${order.price} (${order.status})` : null],
          ["Stop", order?.stop], ["Target", order?.target]])),
    list("Downside risks (specialist objections)", objections, "No objections recorded."),
    h("div", { class: "dc-sec" }, h("h3", {}, "Investor gate now (read-only)"), gate),
    h("div", { class: "dc-sec" }, h("h3", {}, `Earlier decisions for ${d.symbol}`), history.length ? h("ul", {}, history.map(r =>
      h("li", {}, h("button", { class: "dc-link", type: "button", onclick: () => { S.selected = r.id; render(); } }, fmtTime(r.created_at)), " ", decisionBadge(r.action), ` ${reasonOf(r)}`))) : h("p", { class: "dc-none" }, "No earlier decisions for this symbol.")));
  mountGatePanel(gate, d.symbol);
  newsInfluence(newsBox, d.candidate_details?.news_influence);
}

const safeLink = u => /^https?:\/\//i.test(u || "") && !/\s/.test(u);

async function newsInfluence(box, ni) {
  if (!ni) return box.replaceChildren(h("p", { class: "dc-none" }, "No news influence recorded for this decision."));
  const given = ni.given ?? [];
  const stories = await Promise.all(given.slice(0, 10).map(async id => (await safeRead(`news/stories/${id}`)).data ?? { id, missing: true }));
  box.replaceChildren(
    kv([["Items given to the News specialist", String(given.length)],
        ["Downgraded by unverified news", ni.downgraded ? "yes" : "no"],
        ["Blocked by a news risk", ni.risk_block != null ? `yes (risk #${ni.risk_block})` : "no"]]),
    given.length ? h("ul", {}, stories.map(s => s.missing ? h("li", {}, `Story #${s.id}: details unavailable`)
      : h("li", {}, s.title, ` (${String(s.best_class ?? "unclassified").replaceAll("_", " ")}) `,
          ...s.items.filter(i => safeLink(i.link)).slice(0, 2).map(i => h("a", { href: i.link, target: "_blank", rel: "noopener noreferrer" }, ` ${i.source || "link"} `))))) : null);
}

async function newsRisks() {
  const { data, error } = await safeRead("news/risks?state=all");
  if (error) return stateMsg("error", `News risks unavailable: ${error}`);
  return data.risks.length ? newsRiskTable(data.risks) : h("p", { class: "dc-none" }, "No news risks recorded.");
}

let root, render = () => {};

function timeline(box) {
  const rows = filtered();
  if (!rows.length) return box.replaceChildren(stateMsg("empty", "No decisions match."));
  box.replaceChildren(h("ol", { class: "dc-timeline" }, rows.map(r => h("li", {}, h("time", {}, fmtTime(r.created_at)), h("strong", {}, r.symbol), decisionBadge(r.action),
    h("span", {}, reasonOf(r)), h("button", { class: "dc-link", type: "button", onclick: () => { S.selected = r.id; location.hash = "#decisions/all"; } }, "Details")))));
}

async function holds(box) {
  const { data, error } = await safeRead("decision-centre/holds");
  if (error) return box.replaceChildren(stateMsg("error", `Holds unavailable: ${error}`));
  const news = h("div", { class: "gp-news" }, stateMsg("loading", "Loading news risks..."));
  newsRisks().then(el => news.replaceChildren(el));
  box.replaceChildren(
    h("div", { class: "dc-sec" }, h("h3", {}, "News risks (confirmed and unverified; AI cannot clear a confirmed critical risk)"), news),
    h("div", { class: "dc-sec" }, h("h3", {}, "Issuer-wide compliance holds"), data.holds.length ? h("table", { class: "ws-table" },
      h("thead", {}, h("tr", {}, ["Issuer", "Reason", "Since"].map(t => h("th", { scope: "col" }, t)))),
      h("tbody", {}, data.holds.map(x => h("tr", {}, h("td", {}, x.issuer), h("td", {}, "\u26D4 " + x.reason), h("td", {}, fmtTime(x.created_at)))))) : h("p", { class: "dc-none" }, "No active holds.")),
    h("div", { class: "dc-sec" }, h("h3", {}, "Investor gate blocks (latest verdict per symbol is not PASS)"), data.gate_blocks.length ? h("table", { class: "ws-table" },
      h("thead", {}, h("tr", {}, ["Symbol", "Verdict", "Data", "Reasons", "Evaluated"].map(t => h("th", { scope: "col" }, t)))),
      h("tbody", {}, data.gate_blocks.map(x => h("tr", {}, h("td", {}, x.symbol), h("td", {}, badge(x.verdict === "HOLD" ? "\u25A0 HOLD" : "? " + x.verdict, x.verdict === "HOLD" ? "warn" : "neg")),
        h("td", {}, x.data_state), h("td", { class: "dc-reason" }, x.reasons.join("; ") || NR), h("td", {}, fmtTime(x.evaluated_at)))))) : h("p", { class: "dc-none" }, "No gate blocks recorded.")));
}

async function load() {
  const { data, error } = await safeRead("decision-centre/list");
  if (error) return { error };
  S.rows = data;
  return {};
}

onView("decisions", async el => {
  root = el;
  if (!el.childElementCount) el.replaceChildren(stateMsg("loading", "Loading decisions..."));
  const view = ["all", "timeline", "holds"].includes(subview("all")) ? subview("all") : "all";
  const { error } = await load();
  if (error) return el.replaceChildren(stateMsg("error", `Decisions unavailable: ${error}`));
  const body = h("div", { class: "dc-body" });
  el.replaceChildren(tabs("decisions", [["all", "All"], ["timeline", "Timeline"], ["holds", "Holds & blocks"]], view), body);
  if (view === "holds") return holds(body);
  render = (listOnly) => {
    const rows = filtered();
    const results = h("div", { id: "dc-results" }, rows.length ? picker(rows, render) : stateMsg("empty", S.rows.length ? "No decisions match the filter." : "No decisions recorded yet."));
    if (listOnly && body.querySelector("#dc-results")) return body.querySelector("#dc-results").replaceWith(results);
    if (listOnly && body.querySelector("#dc-tl")) return timeline(body.querySelector("#dc-tl"));
    if (view === "timeline") { const box = h("div", { id: "dc-tl" }); body.replaceChildren(panel("Decision timeline", [filters(render), box])); return timeline(box); }
    const side = h("div", {}, stateMsg("empty", "Select a decision (its time) to see the full explanation."));
    body.replaceChildren(h("div", { class: "dc-split" }, panel(`Decisions (${rows.length} of ${S.rows.length})`, [filters(render), results]), panel("Decision detail", side)));
    const row = S.rows.find(r => r.id === S.selected);
    if (row) detail(side, row);
  };
  render();
});

poll("decisions:list", async () => { if (document.documentElement.dataset.nexusWorkspace === "decisions" && !S.selected) { const r = await load(); if (!r.error && root) render(true); } }, 30000, "decisions");
