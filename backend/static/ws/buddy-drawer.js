import { h, panel, table, badge, stateMsg, fmtNum, fmtPct, fmtTime, NexusStore } from "/assets/ws/ui.js";
import { prov } from "/assets/ws/ai-research.js";
import { mountScenarios } from "/assets/ws/forecast.js";

// Global right-side NEXUS Buddy drawer. Open with window event "nexus:buddy-open" (detail: {symbol}) or hash #buddy-drawer.
// (#buddy stays the legacy Research Studio tab.) Figures come from data APIs only; the AI supplies prose, always labelled AI.
const KEY = "nexus.buddy.drawer.chat";
const SYMBOL = /^[A-Z0-9:&._-]{1,54}$/;
let chat, symbol = "", busy = false, opener, drawer, log, input, symbolBox, status, send, historySel;

const store = {
  get() { try { return localStorage.getItem(KEY); } catch { return null; } },
  set(v) { try { localStorage.setItem(KEY, v); } catch { /* storage may be blocked */ } },
};
async function api(path, method = "GET", body) {
  const response = await fetch(path, { method, cache: "no-store", ...(body ? { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) } : {}) });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : `Request failed (${response.status})`);
  return data;
}
const safeLink = (url) => /^https:\/\//i.test(url || "");
const section = (title, ...nodes) => h("section", { class: "bd-sec" }, h("h3", {}, title), ...nodes);
const bullets = (items, empty) => items?.length ? h("ul", {}, items.map(i => h("li", {}, i.text, prov(i.provenance)))) : h("p", { class: "bd-muted" }, empty);

function aiBlock(ai) {
  if (ai.state === "ok") return h("div", { class: "bd-ai" }, h("div", {}, badge("AI", "warn"), ` ${ai.provider} · ${ai.model}`), h("p", {}, ai.text));
  return stateMsg(ai.state === "error" ? "error" : "unavailable", `AI ${ai.state === "error" ? "provider failed" : "unavailable"}: ${ai.reason}. No answer was generated.`);
}

// News stories as text only; the link renders only when https. Verified = official/exchange class, never inferred from the AI.
const story = (x) => h("li", {}, x.link && safeLink(x.link) ? h("a", { href: x.link, target: "_blank", rel: "noopener noreferrer" }, x.title) : x.title,
  ` (${x.publisher}${x.published_at ? ", " + fmtTime(x.published_at) : ""}) `, badge(x.verified ? "verified" : "unverified", x.verified ? "pos" : "warn"), prov("V"));
function newsSections(a) {
  if (!a.news) return [];
  const none = (t) => h("p", { class: "bd-muted" }, t);
  const risks = a.risks || [];
  return [
    section("Catalysts (news)", a.news.state !== "ok" ? stateMsg("unavailable", `News unavailable: ${a.news.reason}`)
      : a.catalysts?.length ? h("ul", { id: "bd-catalysts" }, a.catalysts.map(story)) : none("No positive-stance news in the last 7 days.")),
    section("Open news risks", risks.length ? h("ul", { id: "bd-news-risks" }, risks.map(r => h("li", {}, badge(r.tier, r.tier === "CONFIRMED_CRITICAL" ? "neg" : "warn"),
      ` ${r.topic || "unclassified"}: ${r.review_condition || "under review"}`, prov("C")))) : none("No open news risks on file.")),
    section("News", a.news.state !== "ok" ? stateMsg("unavailable", `News unavailable: ${a.news.reason}`)
      : a.news.stories.length ? h("ul", { id: "bd-news" }, a.news.stories.map(story)) : none("No news stories for this symbol in the last 7 days.")),
  ];
}

function analysisView(a) {
  const scen = h("div", { class: "bd-scen" });
  mountScenarios(scen, a.symbol).catch(e => scen.replaceChildren(stateMsg("error", e.message)));
  const fin = a.financials.state === "ok"
    ? table([{ key: "period_ending", label: "Period" }, { key: "revenue_cr", label: "Revenue Cr", num: true, render: r => fmtNum(r.revenue_cr) },
        { key: "net_profit_cr", label: "Net profit Cr", num: true, render: r => fmtNum(r.net_profit_cr) }], a.financials.rows)
    : stateMsg("unavailable", `Financials unavailable: ${a.financials.reason}`);
  const events = a.intelligence.state === "ok" ? a.intelligence.events : [];
  const links = events.flatMap(e => e.links.filter(l => safeLink(l.url)).map(l => ({ ...l, event: e.title })));
  return h("div", { class: "bd-analysis" },
    h("p", { class: "bd-muted" }, a.price.state === "ok"
      ? h("span", {}, `${a.symbol}: ${fmtNum(a.price.value)} (${fmtPct(a.price.change_pct)}) · ${a.price.source}`, prov("V"))
      : `${a.symbol}: price unavailable (${a.price.reason})`),
    a.blocked ? stateMsg("error", "This issuer is on a manual block; paper BUY is refused by the backend.") : null,
    section("Reasons to buy", bullets(a.reasons_to_buy, "None from the available data.")),
    section("Reasons to avoid", bullets(a.reasons_to_avoid, "None from the available data.")),
    section("Entry conditions", bullets(a.entry_conditions, "None computed.")),
    section("Downside risks", bullets(a.downside_risks, "None computed.")),
    ...newsSections(a),
    section("Evidence", links.length ? h("ul", {}, links.map(l => h("li", {}, h("a", { href: l.url, target: "_blank", rel: "noopener noreferrer" }, `${l.source}: ${l.title || l.event}`), prov("V"))))
      : h("p", { class: "bd-muted" }, "No evidence links on file.")),
    section("Financials", fin),
    section("Corporate intelligence", events.length ? h("ul", {}, events.map(e => h("li", {}, `${e.title} (${e.category}, ${fmtTime(e.published_at)})`, prov("V"))))
      : a.intelligence.state === "ok" ? h("p", { class: "bd-muted" }, "No corporate events on file.") : stateMsg("unavailable", a.intelligence.reason)),
    section("Future scenarios", scen));
}

function turnView(turn) {
  const r = turn.result;
  const body = !r ? stateMsg(turn.status === "FAILED" ? "error" : "loading", `Turn ${turn.status.toLowerCase()}`)
    : r.ai ? [aiBlock(r.ai), r.analysis ? analysisView(r.analysis) : null]
    : [h("div", { class: "bd-ai" }, badge("Buddy"), h("p", {}, r.summary || r.answer || "No summary was recorded for this turn."))];
  return h("article", { class: "bd-turn" }, h("p", { class: "bd-q" }, turn.question), body);
}

async function loadExistingChat() {
  const saved = store.get();
  if (!saved) return null;
  try { return { id: saved, turns: (await api(`/api/buddy/chats/${saved}`)).turns || [] }; } catch { return null; }
}

async function ensureChat() {
  const existing = await loadExistingChat();
  if (existing) return existing;
  const created = await api("/api/buddy/chats", "POST", {});
  store.set(created.id);
  return { id: created.id, turns: [] };
}

async function ask(question) {
  if (busy || !question.trim()) return;
  if (symbol && !SYMBOL.test(symbol)) { status.textContent = "Enter a valid exchange symbol or clear the box."; return; }
  busy = true; send.disabled = true; status.textContent = "Working...";
  try {
    if (!chat) ({ id: chat } = await ensureChat());
    const out = await api(`/api/buddy-analysis/chats/${chat}/ask`, "POST", { id: crypto.randomUUID(), question: question.trim(), symbol });
    log.append(turnView({ question: question.trim(), status: out.status, result: out.result }));
    input.value = ""; status.textContent = "";
    log.lastElementChild.scrollIntoView({ block: "nearest" });
  } catch (error) {
    status.textContent = `Buddy request failed: ${error.message}`;
  } finally { busy = false; send.disabled = false; }
}

async function loadHistory() {
  if (!historySel) return;
  try {
    const list = await api("/api/buddy/chats");
    historySel.replaceChildren(
      ...(Array.isArray(list) && list.length
        ? list.map((c) => h("option", { value: c.id, selected: c.id === chat ? "" : null }, c.title || `Chat ${String(c.id).slice(0, 8)}`))
        : [h("option", { value: chat || "" }, "Current conversation")]),
    );
  } catch { /* keep dropdown resilient */ }
}

async function switchChat(id) {
  if (!id || id === chat) return;
  log.replaceChildren(stateMsg("loading", "Loading conversation..."));
  try {
    const loaded = await api(`/api/buddy/chats/${id}`);
    chat = id;
    store.set(id);
    log.replaceChildren(...(loaded.turns?.length ? loaded.turns.map(turnView)
      : [stateMsg("empty", "No messages in this conversation yet.")]));
  } catch (error) {
    log.replaceChildren(stateMsg("error", `Conversation unavailable: ${error.message}`));
  }
}

async function newChat() {
  status.textContent = "";
  try {
    const created = await api("/api/buddy/chats", "POST", {});
    chat = created.id;
    store.set(chat);
    log.replaceChildren(stateMsg("empty", "Ask about a stock, or press Analyse stock for a structured view."));
    await loadHistory();
  } catch (error) {
    status.textContent = `Could not start new chat: ${error.message}`;
  }
}

async function open(detail) {
  opener = document.activeElement;
  const ctxSymbol = detail?.symbol || NexusStore.get("symbol") || "";
  if (ctxSymbol) { symbol = String(ctxSymbol).toUpperCase(); symbolBox.value = symbol; }
  const ctxEl = document.getElementById("bd-context");
  if (ctxEl) ctxEl.textContent = `Context: ${detail?.workspace || wsNow() || "home"}${symbol ? ` · ${symbol}` : ""}`;
  drawer.hidden = false;
  openWs = wsNow();
  requestAnimationFrame(() => drawer.classList.add("open"));
  input.focus();
  if (!log.childElementCount) {
    loadHistory();
    if (store.get()) {
      log.replaceChildren(stateMsg("loading", "Loading conversation..."));
      const loaded = await loadExistingChat();
      if (loaded) {
        chat = loaded.id;
        log.replaceChildren(...(loaded.turns.length ? loaded.turns.map(turnView)
          : [stateMsg("empty", "Ask about a stock, or press Analyse stock for a structured view.")]));
      } else {
        chat = null;
        log.replaceChildren(stateMsg("empty", "Ask about a stock, or press Analyse stock for a structured view."));
      }
    } else {
      log.replaceChildren(stateMsg("empty", "Ask about a stock, or press Analyse stock for a structured view."));
    }
  } else {
    loadHistory();
  }
}

function close() {
  drawer.classList.remove("open"); drawer.hidden = true;
  if (location.hash === "#buddy-drawer") history.replaceState(null, "", location.pathname + location.search);
  opener?.focus?.();
}

function build() {
  symbolBox = h("input", { type: "text", id: "bd-symbol", "aria-label": "Symbol", placeholder: "Symbol", maxlength: 54, autocomplete: "off",
    oninput: () => { symbol = symbolBox.value.trim().toUpperCase(); } });
  historySel = h("select", { id: "bd-history", "aria-label": "Conversation history", onchange: (e) => switchChat(e.target.value) });
  input = h("textarea", { id: "bd-question", "aria-label": "Ask NEXUS Buddy", rows: 2, maxlength: 4000, placeholder: "Ask about this stock or the market" });
  send = h("button", { type: "submit", class: "primary", id: "bd-send" }, "Ask");
  status = h("p", { class: "bd-status", role: "status" });
  log = h("div", { class: "bd-log", "aria-live": "polite" });
  const ctxLine = h("p", { class: "bd-muted", id: "bd-context" }, "Context: Home");
  const quickRow = h("div", { class: "bd-row", style: "flex-wrap:wrap" },
    ...[["Explain verdict & risks", () => `Explain the latest verdict, supporting evidence, and key risks for ${symbol || "the selected stock"}.`],
        ["Explain portfolio exposure", () => "Explain my current paper portfolio risk, cash utilization, and exposure limits."],
        ["Explain data freshness", () => `Explain market data freshness and any stale/missing evidence for ${symbol || "the current workspace"}.`]]
      .map(([lbl, makeQ]) => h("button", { type: "button", onclick: () => { input.value = makeQ(); input.focus(); } }, lbl)));
  drawer = h("aside", { id: "buddy-drawer", class: "bd", role: "dialog", "aria-label": "NEXUS Buddy", hidden: true, onkeydown: (e) => { if (e.key === "Escape") close(); } },
    h("header", {}, h("h2", {}, "NEXUS Buddy ", badge("AI", "warn")), h("button", { type: "button", id: "bd-close", "aria-label": "Close Buddy", onclick: close }, "Close")),
    h("div", { class: "bd-history-bar" },
      historySel,
      h("button", { type: "button", id: "bd-new-chat", onclick: newChat }, "New chat")),
    ctxLine,
    h("p", { class: "bd-muted" }, "Research support only. Prices and figures come from data sources, never from the AI. Paper trading only."),
    quickRow,
    log,
    h("form", { class: "bd-form", onsubmit: (e) => { e.preventDefault(); ask(input.value); } },
      h("div", { class: "bd-row" }, symbolBox,
        h("button", { type: "button", id: "bd-analyse", onclick: () => symbol ? ask(`Analyse ${symbol}`) : (status.textContent = "Enter a symbol to analyse.") }, "Analyse stock")),
      input, h("div", { class: "bd-row" }, send), status));
  document.body.append(drawer);
}

build();
window.addEventListener("nexus:buddy-open", ({ detail }) => open(detail));
const sync = () => { if (location.hash === "#buddy-drawer" && drawer.hidden) open(); };
window.addEventListener("hashchange", sync);
// The drawer belongs to the workspace it was opened from: leaving that workspace by link closes it.
const wsNow = () => document.documentElement.dataset.nexusWorkspace || "";
let openWs = "";
const follow = () => {
  if (drawer.hidden) { openWs = ""; return; }
  if (location.hash === "#buddy-drawer" || !openWs) openWs = wsNow();
  else if (wsNow() !== openWs) close();
};
window.addEventListener("nexus:view", follow);
window.addEventListener("hashchange", () => queueMicrotask(follow));
sync();
