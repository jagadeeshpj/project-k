import { h, badge, stateMsg, safeRead, fmtTime } from "/assets/ws/ui.js";

const KIND = { PASS: ["pos", "\u2713 PASS"], HOLD: ["warn", "\u25A0 HOLD"], INSUFFICIENT_DATA: ["neg", "? INSUFFICIENT_DATA"] };
const row = (k, v) => h("div", { class: "gp-row" }, h("dt", {}, k), h("dd", {}, v));
const age = (s) => { const m = Math.max(0, Math.round((Date.now() / 1000 - s) / 60)); return m < 90 ? `${m} min ago` : `${Math.round(m / 60)} h ago`; };

const TIER = { CONFIRMED_CRITICAL: ["neg", "CONFIRMED CRITICAL"], SERIOUS_UNVERIFIED: ["warn", "SERIOUS, UNVERIFIED"], ORDINARY_UNVERIFIED: ["warn", "ORDINARY, UNVERIFIED"], MONITORING: ["info", "MONITORING"], CLEARED: ["pos", "CLEARED"] };
const OUTCOME_WAIT = r => r.tier === "CONFIRMED_CRITICAL" ? "Only official resolution evidence can lift it; no clear action exists here." : r.review_condition || "not recorded";

// Read-only list of news risks (both tiers). There is deliberately no clear/acknowledge control, least of all for CONFIRMED_CRITICAL.
export function newsRiskTable(risks) {
  return h("table", { class: "ws-table" },
    h("thead", {}, h("tr", {}, ["Symbol", "Tier", "Topic", "Source", "Verification", "Opened", "Reviews", "Next review"].map(t => h("th", { scope: "col" }, t)))),
    h("tbody", {}, risks.map(r => {
      const [kind, text] = TIER[r.tier] || ["warn", r.tier];
      const last = r.reviews?.[r.reviews.length - 1];
      return h("tr", {},
        h("td", {}, r.symbol || "—"), h("td", {}, badge(text, kind)), h("td", {}, String(r.topic ?? "not recorded").replaceAll("_", " ")),
        h("td", {}, String(r.source_class ?? "not recorded").replaceAll("_", " ")),
        h("td", {}, r.tier === "CONFIRMED_CRITICAL" ? "Confirmed by official or verified source" : "Unverified"),
        h("td", {}, fmtTime(r.opened_at)),
        h("td", {}, r.reviews?.length ? `${r.reviews.length}; last ${fmtTime(last.at)}: ${last.outcome}${last.reachable ? "" : " (sources unreachable)"}` : "none yet"),
        h("td", { class: "dc-reason" }, `${OUTCOME_WAIT(r)}${r.next_review_at ? ` Next: ${fmtTime(r.next_review_at)}.` : ""}`));
    })));
}

// Contract (Decisions lane): read-only view of the investor gate. Display only; the backend still enforces every block.
export async function mountGatePanel(container, symbol) {
  if (!symbol) return container.replaceChildren(stateMsg("empty", "Select an instrument to see its investor gate."));
  container.replaceChildren(stateMsg("loading", `Loading investor gate for ${symbol}...`));
  const { data, error } = await safeRead(`decision-centre/gate/${encodeURIComponent(symbol)}`);
  if (error) return container.replaceChildren(stateMsg("error", `Investor gate unavailable: ${error}`));
  const body = h("div", { class: "gp" });
  if (data.holds.length) body.append(h("p", { class: "gp-alert", role: "alert" }, "\u26D4 Blocked issuer-wide by a compliance hold. ",
    data.holds.map(x => `${x.issuer}: ${x.reason} (since ${fmtTime(x.created_at)}).`).join(" "), " Only a person can dismiss it."));
  const v = data.latest;
  if (data.blocked) body.append(stateMsg("unavailable", "Verdict details are withheld while the hold is active."));
  else if (!v) body.append(h("p", { class: "gp-alert" }, badge("NO VERDICT", "warn"),
    " No verdict on record: manual BUY is blocked until an analysis exists, and autonomous and rotation BUYs stay blocked."));
  else {
    const [kind, text] = KIND[v.verdict] || ["warn", v.verdict];
    const expired = v.expires_at && v.expires_at * 1000 < Date.now();
    body.append(h("div", { class: "gp-head" }, badge(text, kind), badge(`data ${v.data_state}`, v.data_state === "FRESH" ? "pos" : "warn"),
      expired ? badge("verdict expired", "warn") : null));
    body.append(h("dl", { class: "gp-grid" },
      row("Evaluated", `${fmtTime(v.evaluated_at)} (${age(v.evaluated_at)})`),
      row("Valid until", fmtTime(v.expires_at)),
      row("Reporting period end", v.reporting_period_end || "not recorded"),
      row("Published", v.publication_at || "not recorded"),
      row("Stale after", `${v.threshold_days} days`),
      row("Forced override", v.forced ? "recorded" : "none")));
    const list = (title, items) => h("div", {}, h("h3", {}, title), items.length ? h("ul", {}, items.map(i => h("li", {}, i))) : h("p", { class: "gp-none" }, "None recorded."));
    body.append(list("Reasons", v.reasons), list("Warnings", v.warnings));
    body.append(list("Flags", v.flags.map(f => `${f.severity}${f.confirmed ? " (confirmed, AI cannot clear)" : " (unconfirmed, a keyword match is not proof)"}: ${f.message || f.code} [${f.status || "open"}]`)));
    if (data.history.length) body.append(h("p", { class: "gp-none" }, `${data.history.length} earlier verdict(s) on record; latest was ${data.history[0].verdict} at ${fmtTime(data.history[0].evaluated_at)}.`));
  }
  const bare = symbol.split(":").pop().toUpperCase();
  const { data: nr } = await safeRead("news/risks?state=open");
  const mine = (nr?.risks ?? []).filter(r => r.tier !== "CLEARED" && String(r.symbol ?? "").toUpperCase().split(":").pop() === bare);
  if (mine.length) body.append(h("div", { class: "gp-news" }, h("h3", {}, "Open news risk"), newsRiskTable(mine)));
  container.replaceChildren(body);
}
