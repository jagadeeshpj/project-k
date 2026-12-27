// News intelligence UI helpers shared by Radar, Guardian and Research Terminal. Read-only: news text is untrusted, so it is only ever
// rendered through h()/textContent and links only when they are http(s). There is deliberately no clear/acknowledge action here.
import { h, panel, table, badge, stateMsg, safeRead } from "/assets/ws/ui.js";

const TIER = { CONFIRMED_CRITICAL: ["Confirmed critical", "neg"], SERIOUS_UNVERIFIED: ["Serious, unverified", "neg"],
  ORDINARY_UNVERIFIED: ["Unverified", "warn"], MONITORING: ["Monitoring", "info"] };
const STANCE = { positive: "pos", negative: "neg" };
const OFFICIAL = ["exchange_filing", "regulatory", "company_disclosure"];
export const bare = (s) => String(s || "").toUpperCase().split(":").pop();
export const when = (s) => (s ? `${new Date(s * 1000).toLocaleString("en-IN", { timeZone: "Asia/Kolkata", hour12: false })} IST` : "—");
const words = (s) => String(s ?? "—").replaceAll("_", " ");

export function safeHref(url) {
  try { const u = new URL(String(url)); return u.protocol === "http:" || u.protocol === "https:" ? u.href : null; } catch { return null; }
}
export const link = (url) => { const href = safeHref(url); return href ? h("a", { href, target: "_blank", rel: "noopener noreferrer" }, new URL(href).hostname) : "no link"; };

// Open (non-cleared) risks keyed by bare symbol. Returns {map} or {error}.
export async function loadRisks() {
  const r = await safeRead("news/risks?state=open", { refresh: true });
  if (r.error) return { error: r.error };
  const map = new Map();
  for (const x of r.data.risks) { const k = bare(x.symbol); (map.get(k) ?? map.set(k, []).get(k)).push(x); }
  return { map };
}
const worst = (list) => list.reduce((a, b) => (Object.keys(TIER).indexOf(b.tier) < Object.keys(TIER).indexOf(a.tier) ? b : a));
export function riskBadge(risks, symbol) {
  if (risks.error) return h("span", { class: "ws-sub", title: risks.error }, "n/a");
  const list = risks.map.get(bare(symbol));
  if (!list) return h("span", { class: "ws-sub" }, "none");
  const [label, tone] = TIER[worst(list).tier] ?? ["Risk", "warn"];
  return badge(`${label}${list.length > 1 ? ` x${list.length}` : ""}`, tone);
}
export function riskList(risks, symbol) {
  if (risks.error) return stateMsg("unavailable", `News risks unavailable: ${risks.error}`);
  return table([{ key: "tier", label: "Tier", render: (r) => badge(TIER[r.tier]?.[0] ?? r.tier, TIER[r.tier]?.[1] ?? "") }, { key: "topic", label: "Topic", render: (r) => words(r.topic) },
    { key: "source_class", label: "Source", render: (r) => words(r.source_class) }, { key: "opened_at", label: "Opened", render: (r) => when(r.opened_at) },
    { key: "review_condition", label: "Next review", render: (r) => `${r.review_condition || "—"}${r.next_review_at ? ` (${when(r.next_review_at)})` : ""}` },
    { key: "reviews", label: "Reviews", num: true, render: (r) => String(r.reviews?.length ?? 0) }],
  risks.map.get(bare(symbol)) ?? [], { empty: "No open news risk for this symbol.", caption: "Open news risks" });
}

const classBadge = (k) => badge(OFFICIAL.includes(k) ? `Verified: ${words(k)}` : words(k), OFFICIAL.includes(k) ? "pos" : "warn");

// Stories table. opts.onSymbol(sym), opts.tracked (Map), opts.track(sym, story).
export function storiesTable(stories, opts = {}) {
  return table([
    { key: "title", label: "Story" },
    { key: "issuers", label: "Issuers", render: (s) => h("span", {}, s.issuers.length ? s.issuers.map((i) => h("button", { type: "button", onclick: () => opts.onSymbol?.(bare(i.symbol)) }, bare(i.symbol))) : "—") },
    { key: "best_class", label: "Source", render: (s) => classBadge(s.best_class) },
    { key: "stance", label: "Stance", render: (s) => h("span", {}, badge(s.stance || "neutral", STANCE[s.stance] ?? ""), " ", h("small", { class: "ws-sub" }, s.stance_basis || "")) },
    { key: "category", label: "Category", render: (s) => words(s.category) },
    { key: "item_count", label: "Copies", num: true, render: (s) => `${s.item_count} (${s.official_origins} official origin${s.official_origins === 1 ? "" : "s"})` },
    { key: "last_seen", label: "Last seen", render: (s) => when(s.last_seen) },
  ], stories, { empty: "No stories in this window. Feeds are off until verified and enabled in Settings, so nothing is shown rather than guessing.", caption: "News stories" });
}

// Candidates: one row per (untracked issuer, story). Reason is always "news".
export function candidates(stories, opts) {
  const rows = [];
  for (const s of stories) for (const i of s.issuers) if (!opts.tracked.has(bare(i.symbol))) rows.push({ symbol: bare(i.symbol), story: s });
  return table([
    { key: "symbol", label: "Symbol", render: (r) => h("button", { type: "button", onclick: () => opts.onSymbol?.(r.symbol) }, r.symbol) },
    { key: "reason", label: "Reason", render: () => badge("news", "info") },
    { key: "story", label: "Story", render: (r) => r.story.title },
    { key: "class", label: "Source", render: (r) => classBadge(r.story.best_class) },
    { key: "act", label: "Action", render: (r) => h("button", { type: "button", onclick: () => opts.track(r.symbol, r.story) }, `Track ${r.symbol}`) },
  ], rows, { empty: "No untracked stock has a fresh news story.", caption: "News-triggered candidates" });
}

// Radar news sub-view.
export async function radarNews(opts) {
  const r = await safeRead("news?hours=72", { refresh: true });
  if (r.error) return panel("News", stateMsg("unavailable", `News unavailable: ${r.error}`));
  return h("div", { style: "display:grid;gap:var(--gap);min-width:0" }, panel("News-triggered candidates", candidates(r.data.stories, opts)),
    panel(`News stories (${r.data.stories.length}, last 72 h)`, storiesTable(r.data.stories, opts)));
}
export const trackReason = (story) => `news-triggered: ${story.title} ${safeHref(story.link) || ""}`.trim().slice(0, 500);

// Research Terminal News sub-view for one symbol.
export async function symbolNews(symbol) {
  const [list, risks, srcs] = await Promise.all([safeRead(`news?symbol=${encodeURIComponent(symbol)}&hours=720`, { refresh: true }), loadRisks(), safeRead("news/sources")]);
  if (list.error) return stateMsg("unavailable", `News unavailable: ${list.error}`);
  const label = Object.fromEntries((srcs.data?.sources ?? []).map((s) => [s.key, s.label]));
  const details = await Promise.all(list.data.stories.slice(0, 10).map((s) => safeRead(`news/stories/${s.id}`)));
  const cards = list.data.stories.slice(0, 10).map((s, n) => {
    const items = details[n].data?.items ?? [];
    const lead = items.find((i) => i.item_class === s.best_class) ?? items[0];
    const also = [...new Set(items.filter((i) => i !== lead).map((i) => label[i.source] ?? i.source))].filter((x) => x !== (label[lead?.source] ?? lead?.source));
    return h("li", { class: "rt-news" }, h("strong", {}, s.title), " ", classBadge(s.best_class), " ", badge(s.stance || "neutral", STANCE[s.stance] ?? ""),
      h("div", { class: "ws-sub" }, `Stance basis: ${s.stance_basis || "none"} · ${words(s.category)} · last seen ${when(s.last_seen)}`),
      h("div", { class: "ws-sub" }, details[n].error ? `Details unavailable: ${details[n].error}` : `Also reported by: ${also.length ? also.join(", ") : "no other publisher"}`),
      h("div", {}, items.length ? items.map((i) => h("span", {}, link(i.link), " ")) : null));
  });
  return h("div", {}, panel("Open news risks", riskList(risks, symbol)),
    list.data.stories.length ? h("ul", { class: "rt-list" }, cards) : stateMsg("empty", `No news stories for ${symbol} in the last 30 days. Absence of news is not evidence of safety.`));
}
