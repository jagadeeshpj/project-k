import { h, table, badge, stateMsg, fmtNum, fmtPct, fmtTime, NexusStore } from "/assets/ws/ui.js";
import { prov } from "/assets/ws/ai-research.js";
import { mountScenarios } from "/assets/ws/forecast.js";

// NEXUS Buddy Chat v2: ChatGPT / Gemini-style conversational research drawer.
// Calls /api/buddy-v2/chats/{chat}/ask for multi-turn grounded answers with deterministic
// BUY / WAIT / AVOID research stances and ₹X empirical return simulations (paper research only).
const KEY = "nexus.buddy.drawer.chat";
const SYMBOL = /^[A-Z0-9:&._-]{1,54}$/;
let chat, symbol = "", activeSymbols = [], busy = false, opener, drawer, sidebar, threadList, log, input, symbolBox, activePill, status, send, historySel;

const store = {
  get() { try { return localStorage.getItem(KEY); } catch { return null; } },
  set(v) { try { localStorage.setItem(KEY, v); } catch { /* storage may be blocked */ } },
};

async function api(path, method = "GET", body) {
  const response = await fetch(path, {
    method,
    cache: "no-store",
    ...(body ? { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) } : {}),
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : `Request failed (${response.status})`);
  return data;
}

const safeLink = (url) => /^https:\/\//i.test(url || "");
const section = (title, ...nodes) => h("section", { class: "bd-sec" }, h("h4", {}, title), ...nodes);
const bullets = (items, empty) => items?.length ? h("ul", {}, items.map((i) => h("li", {}, i.text, prov(i.provenance)))) : h("p", { class: "bd-muted" }, empty);
const fmtInr = (v) => (v == null || Number.isNaN(Number(v)) ? "—" : `₹${Number(v).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`);

// Safe DOM-only inline markdown renderer (zero innerHTML).
function appendInlineMd(parent, text) {
  const pattern = /(\*\*[^*]+\*\*|`[^`]+`|\*[^*]+\*|\[[^\]]+\]\(https:\/\/[^)\s]+\))/g;
  let last = 0;
  for (const m of String(text || "").matchAll(pattern)) {
    if (m.index > last) parent.append(String(text).slice(last, m.index));
    const tok = m[0];
    if (tok.startsWith("**") && tok.endsWith("**")) {
      parent.append(h("strong", {}, tok.slice(2, -2)));
    } else if (tok.startsWith("`") && tok.endsWith("`")) {
      parent.append(h("code", { class: "bd-code" }, tok.slice(1, -1)));
    } else if (tok.startsWith("*") && tok.endsWith("*")) {
      parent.append(h("em", {}, tok.slice(1, -1)));
    } else {
      const lm = tok.match(/^\[([^\]]+)\]\((https:\/\/[^)\s]+)\)$/);
      if (lm) parent.append(h("a", { href: lm[2], target: "_blank", rel: "noopener noreferrer" }, lm[1]));
      else parent.append(tok);
    }
    last = m.index + tok.length;
  }
  if (last < String(text || "").length) parent.append(String(text).slice(last));
}

function renderMarkdown(md) {
  const frag = document.createDocumentFragment();
  const lines = String(md || "").split(/\r?\n/);
  let list = null;
  const flushList = () => { if (list) { frag.append(list); list = null; } };
  for (const raw of lines) {
    const line = raw.trimEnd();
    if (!line.trim()) { flushList(); continue; }
    if (line.startsWith("### ")) {
      flushList();
      const head = h("h4", { class: "bd-md-h" });
      appendInlineMd(head, line.slice(4));
      frag.append(head);
    } else if (line.startsWith("## ")) {
      flushList();
      const head = h("h3", { class: "bd-md-h" });
      appendInlineMd(head, line.slice(3));
      frag.append(head);
    } else if (/^[-*]\s+/.test(line)) {
      if (!list) list = h("ul", { class: "bd-md-ul" });
      const li = h("li", {});
      appendInlineMd(li, line.replace(/^[-*]\s+/, ""));
      list.append(li);
    } else {
      flushList();
      const p = h("p", { class: "bd-md-p" });
      appendInlineMd(p, line);
      frag.append(p);
    }
  }
  flushList();
  return frag;
}

const story = (x) => h("li", {}, x.link && safeLink(x.link) ? h("a", { href: x.link, target: "_blank", rel: "noopener noreferrer" }, x.title) : x.title,
  ` (${x.publisher}${x.published_at ? ", " + fmtTime(x.published_at) : ""}) `, badge(x.verified ? "verified" : "unverified", x.verified ? "pos" : "warn"), prov("V"));

function stanceTone(v) {
  if (v === "BUY" || v === "BUY SETUP") return "pos";
  if (v === "AVOID") return "neg";
  return "warn";
}

function stockHeaderCard(a, stance, sim) {
  if (!a) return null;
  const p = a.price || {};
  const desk = a.desk_telemetry || {};
  const reg = desk.regime || {};
  const lvl = desk.levels || {};
  const priceLine = p.state === "ok" && p.value != null
    ? `${fmtInr(p.value)}${p.change_pct != null ? ` (${fmtPct(p.change_pct)})` : ""} · ${p.source || "stored"}`
    : `Price unavailable (${p.reason || "no quote"})`;
  const deskParts = [];
  if (reg.regime_label) deskParts.push(reg.regime_label);
  if (lvl.vwap_state && lvl.vwap_state !== "unavailable") deskParts.push(lvl.vwap_state);
  if (lvl.rvol != null) deskParts.push(`RVOL ${Number(lvl.rvol).toFixed(2)}x`);
  const deskLine = deskParts.length ? h("div", { class: "bd-card-sub bd-muted" }, deskParts.join(" · ")) : null;
  const bracket = stance?.entry_price != null
    ? h("div", { class: "bd-card-sub" },
      `Trigger ${fmtInr(stance.entry_price)} · Stop ${fmtInr(stance.stop_loss)} · T1 ${fmtInr(stance.target_price)}`
      + (stance.net_rr != null ? ` · Net R:R ${Number(stance.net_rr).toFixed(2)}` : ""))
    : null;
  const simCard = sim?.status === "ok" && sim.horizons?.["1D"]
    ? h("div", { class: "bd-sim-strip" },
      h("span", { class: "bd-sim-label" }, `₹${Number(sim.amount_inr).toLocaleString("en-IN")} (${sim.quantity} sh)`),
      h("span", {}, `1D p10 ${fmtInr(sim.horizons["1D"].bear_p10_inr)} · p50 ${fmtInr(sim.horizons["1D"].base_p50_inr)} · p90 ${fmtInr(sim.horizons["1D"].bull_p90_inr)}`),
      sim.horizons["3M"] ? h("span", { class: "bd-muted" }, `3M p10–p90: ${fmtInr(sim.horizons["3M"].bear_p10_inr)} to ${fmtInr(sim.horizons["3M"].bull_p90_inr)}`) : null)
    : sim?.reason || sim?.note
      ? h("div", { class: "bd-sim-strip bd-muted" }, sim.note || sim.reason)
      : null;
  return h("div", { class: "bd-stock-card" },
    h("div", { class: "bd-stock-top" },
      h("strong", { class: "bd-sym" }, a.symbol),
      stance ? badge(`${stance.verdict} · ${stance.confidence}`, stanceTone(stance.verdict)) : null,
      stance ? badge("Research only", "info") : null,
      h("span", { class: "bd-price" }, priceLine)),
    deskLine,
    bracket,
    simCard);
}

function dataDrawer(a, openByDefault = false) {
  if (!a) return null;
  const scen = h("div", { class: "bd-scen" });
  const loadScen = () => { if (!scen.dataset.loaded) { scen.dataset.loaded = "1"; mountScenarios(scen, a.symbol).catch((e) => scen.replaceChildren(stateMsg("error", e.message))); } };
  const fin = a.financials?.state === "ok"
    ? table([
      { key: "period_ending", label: "Period" },
      { key: "revenue_cr", label: "Revenue Cr", num: true, render: (r) => fmtNum(r.revenue_cr) },
      { key: "net_profit_cr", label: "Net profit Cr", num: true, render: (r) => fmtNum(r.net_profit_cr) },
    ], a.financials.rows)
    : stateMsg("unavailable", `Financials unavailable: ${a.financials?.reason || "not loaded"}`);
  const events = a.intelligence?.state === "ok" ? a.intelligence.events : [];
  const links = events.flatMap((e) => (e.links || []).filter((l) => safeLink(l.url)).map((l) => ({ ...l, event: e.title })));
  const risks = a.risks || [];
  const none = (t) => h("p", { class: "bd-muted" }, t);

  const details = h("details", { class: "bd-data-drawer", ...(openByDefault ? { open: "" } : {}) },
    h("summary", {}, "Inspect Data & Charts"),
    h("div", { class: "bd-analysis" },
      a.blocked ? stateMsg("error", "This issuer is on a manual block; paper BUY is refused by the backend.") : null,
      section("Reasons to buy", bullets(a.reasons_to_buy, "None from the available data.")),
      section("Reasons to avoid", bullets(a.reasons_to_avoid, "None from the available data.")),
      section("Entry conditions", bullets(a.entry_conditions, "None computed.")),
      section("Downside risks", bullets(a.downside_risks, "None computed.")),
      section("Catalysts (news)", a.news?.state !== "ok" ? stateMsg("unavailable", `News unavailable: ${a.news?.reason || "—"}`)
        : a.catalysts?.length ? h("ul", { id: "bd-catalysts" }, a.catalysts.map(story)) : none("No positive-stance news in the last 7 days.")),
      section("Open news risks", risks.length ? h("ul", { id: "bd-news-risks" }, risks.map((r) => h("li", {},
        badge(r.tier, r.tier === "CONFIRMED_CRITICAL" ? "neg" : "warn"),
        ` ${r.topic || "unclassified"}: ${r.review_condition || "under review"}`, prov("C")))) : none("No open news risks on file.")),
      section("News", a.news?.state !== "ok" ? stateMsg("unavailable", `News unavailable: ${a.news?.reason || "—"}`)
        : a.news.stories?.length ? h("ul", { id: "bd-news" }, a.news.stories.map(story)) : none("No news stories for this symbol in the last 7 days.")),
      section("Evidence", links.length ? h("ul", {}, links.map((l) => h("li", {}, h("a", { href: l.url, target: "_blank", rel: "noopener noreferrer" }, `${l.source}: ${l.title || l.event}`), prov("V")))) : none("No evidence links on file.")),
      section("Financials", fin),
      section("Corporate intelligence", events.length ? h("ul", {}, events.map((e) => h("li", {}, `${e.title} (${e.category}, ${fmtTime(e.published_at)})`, prov("V")))) : none("No corporate events on file.")),
      section("Future scenarios", scen)));
  details.addEventListener("toggle", () => { if (details.open) loadScen(); });
  if (openByDefault) queueMicrotask(loadScen);
  return details;
}

function updateActivePill(syms) {
  activeSymbols = Array.isArray(syms) ? syms.filter(Boolean) : [];
  if (!activePill) return;
  if (!activeSymbols.length) {
    activePill.hidden = true;
    activePill.replaceChildren();
    return;
  }
  activePill.hidden = false;
  activePill.replaceChildren(
    h("span", {}, `Active: ${activeSymbols.join(", ")}`),
    h("button", {
      type: "button",
      class: "bd-pill-x",
      "aria-label": "Clear active symbol context",
      onclick: () => { activeSymbols = []; symbol = ""; symbolBox.value = ""; updateActivePill([]); },
    }, "×"),
  );
}

function turnView(turn) {
  const r = turn.result;
  const userBubble = h("div", { class: "bd-msg bd-msg-user" }, h("div", { class: "bd-bubble bd-bubble-user" }, turn.question));
  if (!r) {
    return h("article", { class: "bd-turn" }, userBubble, stateMsg(turn.status === "FAILED" ? "error" : "loading", `Turn ${String(turn.status || "").toLowerCase()}`));
  }
  const mdText = r.markdown || r.ai?.text || r.summary || r.answer || "No response recorded.";
  const aiMeta = r.ai?.state === "ok"
    ? h("div", { class: "bd-meta" }, badge("AI", "pos"), ` ${r.ai.provider} · ${r.ai.model} (free/local)`)
    : r.ai?.label ? h("div", { class: "bd-meta" }, badge("Buddy", "info"), ` ${r.ai.label}${r.ai.reason ? ` · ${r.ai.reason}` : ""}`) : null;
  const mdBox = h("div", { class: "bd-md" });
  mdBox.append(renderMarkdown(mdText));
  const followups = Array.isArray(r.followups) && r.followups.length
    ? h("div", { class: "bd-followups" }, r.followups.map((q) => h("button", {
      type: "button",
      class: "bd-chip",
      onclick: () => { input.value = q; ask(q, false); },
    }, q)))
    : null;
  const openData = Boolean(r.open_data || r._open_data);
  const assistantBubble = h("div", { class: "bd-msg bd-msg-ai" },
    h("div", { class: "bd-bubble bd-bubble-ai" },
      aiMeta,
      stockHeaderCard(r.analysis, r.stance, r.simulation),
      mdBox,
      r.analysis ? dataDrawer(r.analysis, openData) : null,
      followups));
  return h("article", { class: "bd-turn" }, userBubble, assistantBubble);
}

async function loadExistingChat() {
  const saved = store.get();
  if (!saved) return null;
  try { return await api(`/api/buddy-v2/chats/${saved}`); } catch { return null; }
}

async function ensureChat() {
  const existing = await loadExistingChat();
  if (existing?.id) return existing;
  const created = await api("/api/buddy/chats", "POST", {});
  store.set(created.id);
  return { id: created.id, turns: [], active_symbols: [] };
}

async function ask(question, openData = false) {
  const q = String(question || "").trim();
  if (busy || !q) return;
  if (symbol && !SYMBOL.test(symbol)) { status.textContent = "Enter a valid exchange symbol or clear the box."; return; }
  busy = true; send.disabled = true; status.textContent = "Thinking…";
  try {
    if (!chat) {
      const created = await ensureChat();
      chat = created.id;
    }
    const emptyMsg = log.querySelector(".ws-state");
    if (emptyMsg && !log.querySelector(".bd-turn")) log.replaceChildren();
    const out = await api(`/api/buddy-v2/chats/${chat}/ask`, "POST", {
      id: crypto.randomUUID(),
      question: q,
      symbol: symbol || "",
      open_data: Boolean(openData),
    });
    if (out.result?.active_symbols?.length) updateActivePill(out.result.active_symbols);
    log.append(turnView({ question: q, status: out.status, result: { ...(out.result || {}), _open_data: openData } }));
    input.value = "";
    status.textContent = "";
    log.lastElementChild?.scrollIntoView({ block: "nearest", behavior: "smooth" });
    loadHistory();
  } catch (error) {
    status.textContent = `Buddy request failed: ${error.message}`;
  } finally {
    busy = false;
    send.disabled = false;
  }
}

async function loadHistory() {
  try {
    const list = await api("/api/buddy/chats");
    const items = Array.isArray(list) ? list : [];
    if (historySel) {
      historySel.replaceChildren(
        ...(items.length
          ? items.map((c) => h("option", { value: c.id, ...(c.id === chat ? { selected: "" } : {}) }, c.title || `Chat ${String(c.id).slice(0, 8)}`))
          : [h("option", { value: chat || "" }, "Current conversation")]),
      );
    }
    if (threadList) {
      threadList.replaceChildren(
        ...(items.length
          ? items.slice(0, 25).map((c) => h("button", {
            type: "button",
            class: `bd-thread${c.id === chat ? " active" : ""}`,
            "aria-current": c.id === chat ? "true" : "false",
            onclick: () => switchChat(c.id),
          }, c.title || `Chat ${String(c.id).slice(0, 8)}`))
          : [h("p", { class: "bd-muted" }, "No conversations yet.")]),
      );
    }
  } catch { /* keep UI resilient */ }
}

async function switchChat(id) {
  if (!id || id === chat) return;
  log.replaceChildren(stateMsg("loading", "Loading conversation…"));
  try {
    const loaded = await api(`/api/buddy-v2/chats/${id}`);
    chat = id;
    store.set(id);
    updateActivePill(loaded.active_symbols || []);
    log.replaceChildren(...(loaded.turns?.length ? loaded.turns.map(turnView)
      : [stateMsg("empty", "Ask about any NSE/BSE stock, say \"buy or not\", or simulate \"If I invest ₹15,000 today\".")]));
    loadHistory();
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
    updateActivePill([]);
    symbol = "";
    if (symbolBox) symbolBox.value = "";
    log.replaceChildren(stateMsg("empty", "New chat started. Ask about Tata Power, Cupid, ITC, or \"If I invest ₹15,000 today\"."));
    await loadHistory();
  } catch (error) {
    status.textContent = `Could not start new chat: ${error.message}`;
  }
}

async function open(detail) {
  opener = document.activeElement;
  const ctxSymbol = detail?.symbol || NexusStore.get("symbol") || "";
  if (ctxSymbol) {
    symbol = String(ctxSymbol).toUpperCase();
    symbolBox.value = symbol;
    updateActivePill([symbol]);
  }
  const ctxEl = document.getElementById("bd-context");
  if (ctxEl) ctxEl.textContent = `Workspace: ${detail?.workspace || wsNow() || "home"}`;
  drawer.hidden = false;
  openWs = wsNow();
  requestAnimationFrame(() => drawer.classList.add("open"));
  input.focus();
  if (!log.querySelector(".bd-turn")) {
    loadHistory();
    if (store.get()) {
      log.replaceChildren(stateMsg("loading", "Loading conversation…"));
      const loaded = await loadExistingChat();
      if (loaded) {
        chat = loaded.id;
        updateActivePill(loaded.active_symbols || (symbol ? [symbol] : []));
        log.replaceChildren(...(loaded.turns?.length ? loaded.turns.map(turnView)
          : [stateMsg("empty", "Ask naturally — no stock selector needed. Try \"Tell me about Tata Power\" or \"Cupid buy or not?\".")]));
      } else {
        chat = null;
        log.replaceChildren(stateMsg("empty", "Ask naturally — no stock selector needed. Try \"Tell me about Tata Power\" or \"Cupid buy or not?\"."));
      }
    } else {
      log.replaceChildren(stateMsg("empty", "Ask naturally — no stock selector needed. Try \"Tell me about Tata Power\" or \"Cupid buy or not?\"."));
    }
  } else {
    loadHistory();
  }
}

function close() {
  drawer.classList.remove("open");
  drawer.hidden = true;
  if (location.hash === "#buddy-drawer") history.replaceState(null, "", location.pathname + location.search);
  opener?.focus?.();
}

function build() {
  symbolBox = h("input", {
    type: "text",
    id: "bd-symbol",
    "aria-label": "Optional symbol",
    placeholder: "Optional symbol (auto-detected)",
    maxlength: 54,
    autocomplete: "off",
    oninput: () => { symbol = symbolBox.value.trim().toUpperCase(); },
  });
  activePill = h("span", { class: "bd-active-pill", hidden: "" });
  historySel = h("select", { id: "bd-history", "aria-label": "Conversation history", onchange: (e) => switchChat(e.target.value) });
  threadList = h("div", { class: "bd-thread-list", role: "navigation", "aria-label": "Chat threads" });
  sidebar = h("aside", { id: "bd-sidebar", class: "bd-sidebar" },
    h("button", { type: "button", class: "bd-new-btn", id: "bd-new-chat", onclick: newChat }, "+ New chat"),
    threadList);
  input = h("textarea", {
    id: "bd-question",
    "aria-label": "Ask NEXUS Buddy",
    rows: 2,
    maxlength: 4000,
    placeholder: "Ask anything — e.g. \"Tell me about Tata Power\", \"Buy or not?\", \"If I invest ₹15,000 today\"",
    onkeydown: (e) => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        ask(input.value, false);
      }
    },
  });
  send = h("button", { type: "submit", class: "primary", id: "bd-send" }, "Send");
  status = h("p", { class: "bd-status", role: "status", "aria-live": "polite" });
  log = h("div", { class: "bd-log", "aria-live": "polite" });
  const ctxLine = h("span", { class: "bd-muted", id: "bd-context" }, "Workspace: home");
  const toggleSide = h("button", {
    type: "button",
    class: "bd-icon-btn",
    "aria-label": "Toggle chat threads",
    onclick: () => sidebar.classList.toggle("collapsed"),
  }, "☰");

  const quickRow = h("div", { class: "bd-followups bd-quick-bar" },
    ...["Buy or not?", "If I invest ₹15,000 today", "Key risks", "Compare with peer"]
      .map((lbl) => h("button", { type: "button", class: "bd-chip", onclick: () => { input.value = lbl; input.focus(); } }, lbl)));

  drawer = h("aside", {
    id: "buddy-drawer",
    class: "bd",
    role: "dialog",
    "aria-label": "NEXUS Buddy",
    hidden: true,
    onkeydown: (e) => { if (e.key === "Escape") close(); },
  },
    h("header", { class: "bd-header" },
      h("div", { class: "bd-header-left" }, toggleSide, h("h2", {}, "NEXUS Buddy ", badge("v2", "pos")), activePill),
      h("div", { class: "bd-header-right" }, ctxLine, h("button", { type: "button", id: "bd-close", "aria-label": "Close Buddy", onclick: close }, "Close"))),
    h("div", { class: "bd-body" },
      sidebar,
      h("div", { class: "bd-main" },
        h("div", { class: "bd-history-bar" }, historySel),
        h("p", { class: "bd-disclaimer" }, "Paper-trading research support only · grounded in backend data · never places orders or guarantees returns."),
        log,
        quickRow,
        h("form", { class: "bd-form", onsubmit: (e) => { e.preventDefault(); ask(input.value, false); } },
          h("div", { class: "bd-row bd-tool-row" },
            symbolBox,
            h("button", { type: "button", id: "bd-analyse", onclick: () => (symbol ? ask(`Analyse ${symbol}`, true) : (status.textContent = "Enter a symbol to analyse.")) }, "Analyse stock")),
          h("div", { class: "bd-compose" }, input, send),
          status))));
  document.body.append(drawer);
}

build();
window.addEventListener("nexus:buddy-open", ({ detail }) => open(detail));
const sync = () => { if (location.hash === "#buddy-drawer" && drawer.hidden) open(); };
window.addEventListener("hashchange", sync);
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
