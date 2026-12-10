import { read } from "./nexus-store.js";

const $ = (id) => document.getElementById(id);
const form = $("discovery-form");
const count = new Intl.NumberFormat("en-IN");
const clock = new Intl.DateTimeFormat("en-IN", { timeStyle: "medium", timeZone: "Asia/Kolkata" });
const dayAndTime = new Intl.DateTimeFormat("en-IN", { dateStyle: "medium", timeStyle: "short", timeZone: "Asia/Kolkata" });
const stamp = (value, format = clock) => value ? `${format.format(new Date(value * 1000))} IST` : "—";
let loaded = false;

function words(tag, text) {
  const item = document.createElement(tag);
  item.textContent = text;
  return item;
}

async function refresh() {
  if (window.NexusStore.getPage() !== "scanner") return;
  try {
    const data = await read("discovery");
    const coverage = data.coverage;
    $("discovery-day").textContent = coverage.snapshot_day ?? coverage.day;
    const values = [
      ["Catalog listings / issuers", `${count.format(coverage.universe)} / ${coverage.companies == null ? "—" : count.format(coverage.companies)}`],
      ["Market / paper session", `${(coverage.market_phase ?? "Unknown").replaceAll("_", " ")} / ${(coverage.session_phase ?? "Unknown").replaceAll("_", " ")}`],
      ["Listings in discovery scope", coverage.eligible], ["Eligible primary execution listings", coverage.eligible_tradable_universe ?? "—"],
      ["WebSocket equity subscriptions", coverage.subscribed], ["Unique listings attempted in snapshot", coverage.scanned],
      ["Remaining", coverage.unscanned], ["Coverage", coverage.coverage_pct == null ? "—" : `${coverage.coverage_pct}%`],
      ["Freshly fetched", coverage.quotes_fetched_ok ?? "—"],
      ["Active / no recent trade / feed stale / unavailable", `${coverage.fresh} / ${coverage.quotes_illiquid_no_recent_trade ?? "—"} / ${coverage.quotes_feed_stale ?? coverage.stale} / ${coverage.unavailable}`],
      ["Unavailable reasons", Object.entries(coverage.unavailable_reasons ?? {}).map(([reason, total]) => `${reason.replaceAll("_", " ")} ${count.format(total)}`).join(" · ") || "—"],
      ["Latest discovery snapshot", stamp(coverage.snapshot_at, dayAndTime)],
      ["Current executable quote candidates", coverage.executable_candidates_count ?? coverage.candidates], ["Saved lists / open paper positions", `${coverage.watchlists} / ${coverage.positions}`],
      ["Current batch", coverage.batch.join(", ") || "—"], ["Next scan", stamp(coverage.next_rotation)],
      ["Last full scan attempt", stamp(coverage.last_full_at, dayAndTime)], ["Estimated remaining time", coverage.estimated_seconds == null ? "—" : `${coverage.estimated_seconds} s`],
      ["Upstox request windows", (data.quota ?? []).map((window) => `${window.used}/${window.limit} per ${window.window_seconds}s`).join(" · ") || "—"]
    ];
    $("discovery-coverage").replaceChildren(...values.flatMap(([name, value]) =>
      [words("span", name), words("strong", typeof value === "number" ? count.format(value) : value)]));
    const reasons = Object.entries(coverage.subscription_reasons).filter(([, value]) => value !== "Catalog allocation").slice(0, 35);
    const table = document.createElement("table");
    const header = table.createTHead().insertRow();
    for (const cell of ["Streaming instrument", "Allocation reason"]) header.append(words("th", cell));
    const body = table.createTBody();
    for (const [symbol, reason] of reasons) {
      const row = body.insertRow();
      row.insertCell().textContent = symbol;
      row.insertCell().textContent = reason;
    }
    $("discovery-priorities").replaceChildren(reasons.length ? table : words("p", "No priority allocations are active."));
    const changes = coverage.subscription_changes.slice(0, 16);
    if (changes.length) {
      const log = document.createElement("details");
      log.append(words("summary", "Recent subscription changes"));
      for (const change of changes) log.append(words("p", `${stamp(change.at)} · ${change.symbol} · ${change.action} · ${change.reason}`));
      $("discovery-priorities").append(log);
    }
    if (!loaded) {
      form.elements.watchlist_id.replaceChildren(new Option("Any listing", ""), ...data.watchlists.map((item) => new Option(item.name, item.id)));
      for (const [key, value] of Object.entries(data.policy)) form.elements[key].value = value ?? "";
      loaded = true;
    }
  } catch (error) { $("discovery-status").textContent = error.message; }
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  const raw = Object.fromEntries(new FormData(form));
  const policy = { ...raw };
  for (const key of ["watchlist_id", "min_price", "max_price", "min_turnover", "min_change_pct"]) {
    policy[key] = raw[key] === "" ? null : Number(raw[key]);
  }
  try {
    const response = await fetch("/api/discovery/policy", { method: "PUT", cache: "no-store",
      headers: { "Content-Type": "application/json" }, body: JSON.stringify(policy) });
    const data = await response.json();
    if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Check the discovery limits.");
    $("discovery-status").textContent = "Policy saved. The next discovery batch will apply it.";
    await refresh();
  } catch (error) { $("discovery-status").textContent = error.message; }
});

window.addEventListener("hashchange", () => { loaded = false; refresh(); });
if (window.NexusStore) window.NexusStore.registerPoller("discovery", refresh, 8_000, ["scanner"]);
else setInterval(refresh, 8_000);
refresh();
