/**
 * Centralized NEXUS PRO frontend state store, 6-workspace route/tab registry,
 * scroll-position registry, and visibility/route-aware polling lifecycle manager.
 */
export const WORKSPACES = {
  mission: { label: "Mission Control", section: "AI OPERATIONS", tabs: [] },
  radar: { label: "Opportunity Radar", section: "DISCOVERY & TRACKING", tabs: [] },
  decisions: { label: "Decision Centre", section: "DECISIONS & EVIDENCE", tabs: [] },
  guardian: { label: "Portfolio Guardian", section: "POSITIONS & ROTATION", tabs: [] },
  "research-terminal": { label: "Research Terminal", section: "COMPANY RESEARCH", tabs: [] },
  lab: { label: "Performance Lab", section: "ANALYTICS & VALIDATION", tabs: [] },
  overview: {
    label: "Overview",
    section: "OPERATIONAL SUMMARY",
    tabs: [],
  },
  terminal: {
    label: "Trading Terminal",
    section: "TRADING WORKSPACE",
    tabs: [
      { id: "chart", label: "Chart & Execution" },
      { id: "scanner", label: "Market Scanner" },
      { id: "session", label: "Session Controls" },
    ],
  },
  "ai-center": {
    label: "AI Command Center",
    section: "INTELLIGENCE & ROUTING",
    tabs: [
      { id: "live", label: "Live Activity & Agents" },
      { id: "agents", label: "Decision Review" },
      { id: "router", label: "AI Router & Usage" },
    ],
  },
  "research-studio": {
    label: "Research Studio",
    section: "RESEARCH & INTELLIGENCE",
    tabs: [
      { id: "market-research", label: "Market Research" },
      { id: "buddy", label: "AI Buddy" },
      { id: "investment", label: "Investment & IPOs" },
      { id: "intelligence", label: "Corporate Intelligence" },
    ],
  },
  portfolio: {
    label: "Portfolio & Analytics",
    section: "PORTFOLIO & BACKTESTING",
    tabs: [
      { id: "blotter", label: "Paper Portfolio & Blotter" },
      { id: "performance", label: "Performance & Stress" },
      { id: "holdings", label: "My Holdings" },
      { id: "backtest", label: "Backtest Laboratory" },
    ],
  },
  settings: {
    label: "Settings",
    section: "SYSTEM & CONFIGURATION",
    tabs: [
      { id: "upstox", label: "Upstox & Market Data" },
      { id: "ai", label: "AI Providers & Engine" },
      { id: "risk", label: "Risk & Costs" },
      { id: "notifications", label: "Notifications" },
      { id: "system", label: "System, Recovery & Preferences" },
    ],
  },
};

export const LEGACY_ROUTE_MAP = {
  mission: { workspace: "mission", tab: null, view: "mission" },
  radar: { workspace: "radar", tab: null, view: "radar" },
  decisions: { workspace: "decisions", tab: null, view: "decisions" },
  guardian: { workspace: "guardian", tab: null, view: "guardian" },
  "research-terminal": { workspace: "research-terminal", tab: null, view: "research-terminal" },
  lab: { workspace: "lab", tab: null, view: "lab" },
  overview: { workspace: "overview", tab: null, view: "overview" },
  command: { workspace: "overview", tab: null, view: "overview" },
  terminal: { workspace: "terminal", tab: "chart", view: "chart" },
  chart: { workspace: "terminal", tab: "chart", view: "chart" },
  scanner: { workspace: "terminal", tab: "scanner", view: "scanner" },
  session: { workspace: "terminal", tab: "session", view: "session" },
  "ai-center": { workspace: "ai-center", tab: "live", view: "live" },
  live: { workspace: "ai-center", tab: "live", view: "live" },
  monitor: { workspace: "ai-center", tab: "live", view: "monitor" },
  agents: { workspace: "ai-center", tab: "agents", view: "agents" },
  "ai-router": { workspace: "ai-center", tab: "router", view: "ai-router" },
  usage: { workspace: "ai-center", tab: "router", view: "usage" },
  "research-studio": { workspace: "research-studio", tab: "market-research", view: "market-research" },
  "market-research": { workspace: "research-studio", tab: "market-research", view: "market-research" },
  buddy: { workspace: "research-studio", tab: "buddy", view: "buddy" },
  investment: { workspace: "research-studio", tab: "investment", view: "investment" },
  intelligence: { workspace: "research-studio", tab: "intelligence", view: "intelligence" },
  portfolio: { workspace: "portfolio", tab: "blotter", view: "portfolio" },
  performance: { workspace: "portfolio", tab: "performance", view: "performance" },
  holdings: { workspace: "portfolio", tab: "holdings", view: "holdings" },
  research: { workspace: "portfolio", tab: "backtest", view: "research" },
  settings: { workspace: "settings", tab: "system", view: "settings" },
  upstox: { workspace: "settings", tab: "upstox", view: "upstox" },
  providers: { workspace: "settings", tab: "ai", view: "providers" },
  engine: { workspace: "settings", tab: "ai", view: "engine" },
  "intelligence-settings": { workspace: "settings", tab: "ai", view: "intelligence-settings" },
  risk: { workspace: "settings", tab: "risk", view: "risk" },
  notifications: { workspace: "settings", tab: "notifications", view: "notifications" },
  system: { workspace: "settings", tab: "system", view: "system" },
  recovery: { workspace: "settings", tab: "system", view: "recovery" },
};

// "#settings/<section>" -> the existing settings tab/view that holds that section.
const SETTINGS_SUB = {
  general: { workspace: "settings", tab: "system", view: "settings" },
  appearance: { workspace: "settings", tab: "system", view: "settings" },
  "market-data": LEGACY_ROUTE_MAP.upstox,
  "trading-risk": LEGACY_ROUTE_MAP.risk,
  research: LEGACY_ROUTE_MAP.engine,
  "ai-providers": LEGACY_ROUTE_MAP.providers,
  notifications: LEGACY_ROUTE_MAP.notifications,
  storage: LEGACY_ROUTE_MAP.recovery,
  security: { workspace: "settings", tab: "system", view: "settings" },
  diagnostics: LEGACY_ROUTE_MAP.system,
};

const activeTabs = {
  terminal: "chart",
  "ai-center": "live",
  "research-studio": "market-research",
  portfolio: "blotter",
  settings: "upstox",
};

const SAVED_EXCHANGE = (() => {
  try {
    const v = localStorage.getItem("nexus.exchange");
    return v === "NSE" || v === "BSE" || v === "BOTH" ? v : "BOTH";
  } catch { return "BOTH"; }
})();

const state = {
  workspace: "mission",
  tab: null,
  page: "mission",
  symbol: "",
  exchange: SAVED_EXCHANGE,
  connected: false,
  session: null,
  marketCoverage: null,
  agents: null,
  portfolio: null,
  preferences: null,
};

const scrollPositions = new Map();
const listeners = new Map();
const pollers = new Map();
const readings = new Map();

export async function read(path, { maxAge = 800, refresh = false } = {}) {
  const entry = readings.get(path);
  if (entry?.pending) return entry.pending;
  if (!refresh && entry?.value !== undefined && Date.now() - entry.at < maxAge) return entry.value;
  const pending = fetch(`/api/${path}`, { cache: "no-store" }).then(async response => {
    const value = await response.json();
    if (!response.ok) throw new Error(typeof value.detail === "string" ? value.detail : `Request failed (${response.status})`);
    readings.set(path, { value, at: Date.now() });
    return value;
  }).catch(error => {
    readings.delete(path);
    throw error;
  });
  readings.set(path, { pending });
  return pending;
}

function emit(slice, value) {
  const subs = listeners.get(slice);
  if (!subs) return;
  for (const fn of subs) {
    try { fn(value, state); } catch { /* keep other subscribers isolated */ }
  }
}

export const NexusStore = {
  WORKSPACES,
  LEGACY_ROUTE_MAP,

  get(slice) {
    return slice ? state[slice] : { ...state };
  },

  set(slice, value) {
    state[slice] = value;
    emit(slice, value);
  },

  subscribe(slice, fn) {
    if (!listeners.has(slice)) listeners.set(slice, new Set());
    listeners.get(slice).add(fn);
    return () => listeners.get(slice)?.delete(fn);
  },

  getPage() {
    return state.page;
  },

  getWorkspace() {
    return state.workspace;
  },

  getTab(workspace = state.workspace) {
    return activeTabs[workspace] ?? null;
  },

  getExchange() {
    return state.exchange;
  },

  setExchange(next) {
    const val = next === "NSE" || next === "BSE" ? next : "BOTH";
    if (state.exchange === val) return val;
    state.exchange = val;
    try { localStorage.setItem("nexus.exchange", val); } catch { /* ignore */ }
    readings.clear();
    emit("exchange", val);
    return val;
  },

  resolveRoute(rawHash) {
    let route = (rawHash || "").replace(/^#/, "").split("?")[0];
    // "#radar/ipos": base selects the workspace, the sub-view is read by the workspace module (ws/ui.js subview()).
    let [base, sub = null] = route.split("/");
    // "#buddy-drawer" is an overlay (ws/buddy-drawer.js), not a view: keep Mission Control underneath, no unknown-route toast.
    if (route === "buddy-drawer") return { ...LEGACY_ROUTE_MAP.mission, tab: null, route, sub: null };
    let unknown = null;
    let mapped = LEGACY_ROUTE_MAP[base] && (sub == null || !LEGACY_ROUTE_MAP[base].tab) ? LEGACY_ROUTE_MAP[base] : LEGACY_ROUTE_MAP[route];
    if (base === "settings" && sub && SETTINGS_SUB[sub]) mapped = SETTINGS_SUB[sub];
    if (!mapped) {
      // Empty or unknown hash lands on Mission Control; shell.js toasts the unknown case and fixes the URL.
      unknown = route; route = "mission"; sub = null; mapped = LEGACY_ROUTE_MAP.mission;
    }
    const tab = mapped.tab || activeTabs[mapped.workspace] || null;
    if (tab) activeTabs[mapped.workspace] = tab;
    return { ...mapped, tab, route, sub, unknown };
  },

  /**
   * Return the set of internal `data-views` tokens that should be visible for (workspace, tab, view).
   */
  activeViews(workspace, tab, view) {
    if (workspace === "missing") return new Set(["missing"]);
    if (view === "monitor") return new Set(["monitor"]);
    if (workspace === "overview") return new Set(["overview"]);
    if (workspace === "terminal") {
      if (tab === "scanner") return new Set(["scanner"]);
      if (tab === "session") return new Set(["session"]);
      return new Set(["chart"]);
    }
    if (workspace === "ai-center") {
      if (tab === "agents") return new Set(["agents"]);
      if (tab === "router") return new Set(["ai-router", "usage"]);
      return new Set(["live"]);
    }
    if (workspace === "research-studio") {
      if (tab === "buddy") return new Set(["buddy"]);
      if (tab === "investment") return new Set(["investment"]);
      if (tab === "intelligence") return new Set(["intelligence"]);
      return new Set(["market-research"]);
    }
    if (workspace === "portfolio") {
      if (tab === "performance") return new Set(["performance"]);
      if (tab === "holdings") return new Set(["holdings"]);
      if (tab === "backtest") return new Set(["research"]);
      return new Set(["portfolio"]);
    }
    if (workspace === "settings") {
      if (tab === "upstox") return new Set(["upstox"]);
      if (tab === "ai") return new Set(["providers", "engine", "intelligence-settings"]);
      if (tab === "risk") return new Set(["risk"]);
      if (tab === "notifications") return new Set(["notifications"]);
      return new Set(["settings", "recovery", "system"]);
    }
    return new Set([view]);
  },

  rememberScroll(workspaceEl) {
    const prevKey = `${state.workspace}:${state.tab ?? ""}`;
    if (workspaceEl && state.workspace) scrollPositions.set(prevKey, workspaceEl.scrollTop);
  },

  setPage(nextPage, workspaceEl, meta = {}) {
    state.workspace = meta.workspace ?? state.workspace;
    state.tab = meta.tab ?? null;
    if (state.tab && state.workspace in activeTabs) activeTabs[state.workspace] = state.tab;
    state.page = nextPage;
    emit("page", nextPage);
    emit("route", { workspace: state.workspace, tab: state.tab, page: nextPage });
    if (workspaceEl) {
      const nextKey = `${state.workspace}:${state.tab ?? ""}`;
      const saved = scrollPositions.get(nextKey) ?? 0;
      requestAnimationFrame(() => {
        if (state.page === nextPage) workspaceEl.scrollTop = saved;
      });
    }
    this.tickPollers(true);
  },

  registerPoller(id, fn, intervalMs, pages = null) {
    const prev = pollers.get(id);
    if (prev?.timer) clearInterval(prev.timer);
    const entry = {
      id,
      fn,
      intervalMs,
      pages: pages ? new Set(pages) : null,
      lastRun: 0, pending: false,
      timer: null,
    };
    const runIfActive = (force = false) => {
      if (entry.pending || document.visibilityState === "hidden") return;
      if (entry.pages && !entry.pages.has(state.page) && !entry.pages.has(state.workspace)) return;
      const now = Date.now();
      if (now - entry.lastRun < (force ? 350 : entry.intervalMs - 100)) return;
      entry.lastRun = now;
      entry.pending = true;
      Promise.resolve().then(entry.fn).catch(() => {}).finally(() => { entry.pending = false; });
    };
    entry.runIfActive = runIfActive;
    entry.timer = setInterval(() => runIfActive(false), intervalMs);
    pollers.set(id, entry);
    return () => {
      clearInterval(entry.timer);
      pollers.delete(id);
    };
  },

  tickPollers(force = false) {
    for (const entry of pollers.values()) {
      entry.runIfActive(force);
    }
  },
};

document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible") NexusStore.tickPollers(true);
});

window.NexusStore = NexusStore;
