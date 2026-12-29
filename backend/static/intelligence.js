const $ = (id) => document.getElementById(id);
const text = (id, value) => { $(id).textContent = value; };
const date = new Intl.DateTimeFormat("en-IN", { dateStyle: "medium", timeZone: "Asia/Kolkata" });
const dateTime = new Intl.DateTimeFormat("en-IN", { dateStyle: "medium", timeStyle: "short", timeZone: "Asia/Kolkata" });
const stamp = (value, dateOnly = false) => value == null ? "Unavailable"
  : (dateOnly ? date : dateTime).format(new Date(value * 1000));
const FIELD_IDS = ["interval_minutes", "market_interval_minutes", "materiality", "min_origins", "freshness_hours", "volume_threshold",
  "price_z_threshold", "ownership_delta_pp", "distress_drop_pct", "ai_reviews_per_day"];
const VIEWS = [
  ["Radar", {}], ["Announcements", { category: "announcement" }], ["Public insider disclosures", { category: "insider" }],
  ["Institutional", { category: "institutional" }], ["Deals", { category: "deals" }],
  ["Contracts", { category: "contracts" }], ["Distress", { category: "distress" }],
  ["Volume", { category: "volume" }], ["Credit ratings", { category: "rating" }],
  ["Promoter", { category: "promoter" }], ["Upcoming", { upcoming: "true" }],
  ["Opportunity leaderboard", { sort: "score" }],
];
const node = (tag, content, css) => {
  const element = document.createElement(tag);
  if (content != null) element.textContent = content;
  if (css) element.className = css;
  return element;
};
let selectedView = 0;
let catalog;
let loadNumber = 0;
let activeEvent;
let statusRead;

async function api(path, method = "GET", body) {
  const options = { method, cache: "no-store" };
  if (body !== undefined) {
    options.headers = { "Content-Type": "application/json" };
    options.body = JSON.stringify(body);
  }
  const response = await fetch("/api/intelligence/" + path, options);
  const result = await response.json();
  if (!response.ok) throw new Error(typeof result.detail === "string" ? result.detail : "Invalid request");
  return result;
}

function button(title, handler, css) {
  const control = node("button", title, css);
  control.type = "button";
  control.addEventListener("click", handler);
  return control;
}

function table(id, labels, rows, emptyMessage) {
  const container = $(id);
  if (!rows.length) { container.replaceChildren(node("p", emptyMessage, "empty")); return; }
  const grid = node("table");
  const head = grid.createTHead().insertRow();
  for (const label of labels) {
    const cell = node("th", label);
    cell.scope = "col";
    head.append(cell);
  }
  const body = grid.createTBody();
  for (const cells of rows) {
    const row = body.insertRow();
    for (const value of cells) {
      const cell = row.insertCell();
      if (value instanceof Node) cell.append(value);
      else cell.textContent = value ?? "—";
    }
  }
  container.replaceChildren(grid);
}

function options(values, includeAll = false) {
  const entries = includeAll ? [["", "All categories"], ...Object.entries(values)] : Object.entries(values);
  return entries.map(([value, label]) => {
    const item = node("option", label);
    item.value = value;
    return item;
  });
}

async function getCatalog() {
  if (!catalog) {
    catalog = await api("settings");
    $("intel-category").replaceChildren(...options(catalog.categories, true));
    $("intel-reference-category").replaceChildren(...options(catalog.categories));
  }
  return catalog;
}

function pairs(element, items) {
  const list = node("dl");
  for (const [label, value] of items) list.append(node("dt", label), node("dd", value));
  element.append(list);
}

async function showEvent(id) {
  activeEvent = id;
  try {
    const event = await api("events/" + id);
    if (activeEvent !== id) return;
    const wrapper = $("intel-detail");
    const top = node("div", undefined, "intel-evidence");
    top.append(node("h3", event.title), node("p", (event.symbol || "Unlinked / macro") + " · " +
      (catalog.categories[event.category] || event.category)));
    pairs(top, [["Materiality", event.materiality + " / 100"], ["Source origins", String(event.origin_count)],
      ["Contradictory implications", event.conflict ? "Opposing implications recorded" : "None recorded"],
      ["Effective date", stamp(event.effective_at, true)]]);
    wrapper.replaceChildren(top);
    text("intel-evidence-count", event.evidence_count + " records");
    for (const record of event.evidence) {
      const block = node("article", undefined, "intel-evidence");
      block.append(node("h3", record.title), node("p", (catalog.providers[record.source] ?? "Manual reference") +
        " · " + record.reliability));
      pairs(block, [["Published", stamp(record.published_at, record.metrics.publication_precision === "date")],
        ["First public time", stamp(record.first_public_at)], ["Retrieved", stamp(record.retrieved_at)],
        ["Implication", record.stance], ["Confidence limits", record.limitation]]);
      if (record.positive) block.append(node("p", record.positive, "up"));
      if (record.negative) block.append(node("p", record.negative, "down"));
      const measured = Object.entries(record.metrics).filter(([key, value]) => key !== "publication_precision" && value != null);
      if (measured.length) pairs(block, measured.map(([key, value]) => [key.replaceAll("_", " "), String(value)]));
      const link = record.original_url || record.source_url;
      if (link?.startsWith("https://")) {
        const source = node("a", record.original_url ? "Open original public reference" : "Open provider endpoint");
        source.href = link;
        source.target = "_blank";
        source.rel = "noopener noreferrer";
        block.append(source);
      }
      wrapper.append(block);
    }
    if (event.related.length) {
      const related = node("section", undefined, "intel-evidence");
      related.append(node("h3", "Nearby events for this issuer"),
        node("p", "Timing overlap only. These events do not establish causation."));
      const list = node("ul");
      for (const item of event.related) {
        const row = node("li");
        row.append(button(item.title, () => showEvent(item.id), "symbol-button"));
        list.append(row);
      }
      related.append(list);
      wrapper.append(related);
    }
  } catch (error) { text("intel-detail", error.message); }
}

async function loadEvents() {
  const generation = ++loadNumber;
  const params = new URLSearchParams(VIEWS[selectedView][1]);
  if ($("intel-category").value) params.set("category", $("intel-category").value);
  if ($("intel-symbol").value.trim()) params.set("symbol", $("intel-symbol").value.trim().toUpperCase());
  const result = await api("events?" + params);
  if (generation !== loadNumber) return;
  table("intel-events", ["Issuer", "Public event", "Materiality", "Origins", "Time"], result.map((item) => {
    const label = button(item.title, () => { showEvent(item.id); }, "symbol-button");
    label.title = item.title;
    return [item.symbol || "—", label, String(item.materiality), String(item.origin_count),
      item.effective_at && selectedView === 10 ? stamp(item.effective_at, true)
        : item.published_at == null ? "Unavailable" : stamp(item.published_at, true)];
  }), "No matching evidence collected. Check source health or add a verified public reference.");
  if (!activeEvent && result.length) await showEvent(result[0].id);
}

async function refreshRadar() {
  await getCatalog();
  await Promise.all([loadEvents(), loadStatus()]);
}

async function loadStatus() {
  if (statusRead) return statusRead;
  statusRead = (async () => {
    const status = await api("status");
    text("intel-state", !status.enabled ? "Paused" : status.refreshing ? "Refreshing" : "Scheduled");
    text("intel-alerts", status.alerts);
    text("intel-coverage", status.covered_symbols);
    text("intel-holds-count", status.holds.length);
    text("intel-next", status.last_error ? "Worker error · " + status.last_error
      : status.next_refresh ? "Next pass · " + stamp(status.next_refresh) : "");
    $("intel-refresh").disabled = status.refreshing || !status.enabled;
    table("intel-sources", ["Provider", "State", "New evidence", "Checked", "Issue"],
      Object.entries(catalog.providers).map(([id, label]) => {
        const checked = status.sources.find((entry) => entry.source === id);
        const enabled = status.settings.providers.includes(id);
        return [label, enabled ? checked?.status ?? "NOT CHECKED" : "DISABLED",
          checked?.count, stamp(checked?.checked_at), checked?.error];
      }), "No collection sources configured.");
    table("intel-holds", ["Issuer", "Reason", "Opened", "Disposition"], status.holds.map((hold) => [
      hold.issuer, hold.reason, stamp(hold.created_at),
      button("Discard and clear hold", async () => {
        if (!await window.nexusConfirm("Discard and clear hold", "Confirm review of " + hold.issuer + ". Discard the suspect material and clear the entry hold?")) return;
        try {
          await api("holds/" + encodeURIComponent(hold.issuer) + "/dismiss", "POST");
          await loadStatus();
          text("intel-message", "Hold cleared. Suspect material remains excluded.");
        } catch (error) { text("intel-message", error.message); }
      }),
    ]), "No active information compliance holds.");
  })();
  try { await statusRead; }
  finally { statusRead = null; }
}

function showTabs() {
  $("intel-tabs").replaceChildren(...VIEWS.map(([label], index) => {
    const control = button(label, () => {
      selectedView = index;
      $("intel-category").value = "";
      for (const [buttonIndex, item] of [...$("intel-tabs").children].entries()) {
        item.setAttribute("aria-pressed", String(index === buttonIndex));
      }
      loadEvents().catch((error) => text("intel-message", error.message));
    });
    control.setAttribute("aria-pressed", String(selectedView === index));
    return control;
  }));
}
showTabs();

let filterTimer;
for (const id of ["intel-category", "intel-symbol"]) $(id).addEventListener("input", () => {
  clearTimeout(filterTimer);
  filterTimer = setTimeout(() => loadEvents().catch((error) => text("intel-message", error.message)), 160);
});
$("intel-refresh").addEventListener("click", async () => {
  $("intel-refresh").disabled = true;
  text("intel-message", "Refreshing permitted sources…");
  try {
    await api("refresh", "POST");
    text("intel-message", "Refresh completed. Source health shows any errors.");
    await refreshRadar();
  } catch (error) { text("intel-message", error.message); }
  finally { $("intel-refresh").disabled = false; }
});
$("intel-hold-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    await api("holds", "POST", { identifier: $("intel-issuer").value, reason: $("intel-hold-reason").value });
    $("intel-issuer").value = "";
    text("intel-message", "New automated entries blocked pending review.");
    await loadStatus();
  } catch (error) { text("intel-message", error.message); }
});
$("intel-reference-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const value = $("intel-reference-date").value;
  try {
    const result = await api("references", "POST", { symbol: $("intel-reference-symbol").value,
      category: $("intel-reference-category").value, title: $("intel-reference-title").value,
      url: $("intel-reference-url").value, published_at: value ? value + ":00+05:30" : null,
      public_authorized: $("intel-reference-attest").checked, stance: $("intel-reference-stance").value });
    event.target.reset();
    text("intel-message", { RECORDED: "Public reference recorded for human review.",
      UNCHANGED: "No new record.", QUARANTINED: "Suspect material excluded and issuer placed on hold.",
      DISCARDED: "Unverified material discarded." }[result.status]);
    await refreshRadar();
    if (result.id) await showEvent(result.id);
  } catch (error) { text("intel-message", error.message); }
});

function switches(id, values, selected) {
  $(id).replaceChildren(...Object.entries(values).map(([key, title]) => {
    const label = node("label");
    const toggle = node("input");
    toggle.type = "checkbox";
    toggle.value = key;
    toggle.checked = selected.includes(key);
    label.append(toggle, document.createTextNode(title));
    return label;
  }));
}
async function fillSettings() {
  await getCatalog();
  const { values } = await api("settings");
  $("intel-enabled").checked = values.enabled;
  $("intel-symbols").value = values.symbols.join(", ");
  $("intel-sec_contact").value = values.sec_contact;
  for (const field of FIELD_IDS) $("intel-" + field).value = values[field];
  switches("intel-providers", catalog.providers, values.providers);
  switches("intel-categories", catalog.categories, values.categories);
}

$("intel-settings").addEventListener("submit", async (event) => {
  event.preventDefault();
  const selected = (id) => [...$(id).querySelectorAll("input:checked")].map((item) => item.value);
  const body = {
    enabled: $("intel-enabled").checked, symbols: $("intel-symbols").value.toUpperCase().split(",").map((item) => item.trim()).filter(Boolean),
    providers: selected("intel-providers"), categories: selected("intel-categories"),
    sec_contact: $("intel-sec_contact").value.trim(),
    ...Object.fromEntries(FIELD_IDS.map((field) => [field, $("intel-" + field).valueAsNumber])),
  };
  $("intel-save").disabled = true;
  try {
    await api("settings", "PUT", body);
    text("intel-settings-message", "Settings saved.");
  } catch (error) { text("intel-settings-message", error.message); }
  finally { $("intel-save").disabled = false; }
});

let settingsLoading = null;
function isSettingsActive() {
  const page = window.NexusStore?.getPage?.() || "";
  if (["intelligence-settings", "settings", "system", "recovery"].includes(page) || page.startsWith("settings")) return true;
  const sec = document.querySelector('section[data-views="intelligence-settings"]');
  return !!(sec && !sec.hidden);
}
function navigate() {
  if (window.NexusStore.getPage() === "intelligence") refreshRadar().catch((error) => text("intel-message", error.message));
  if (isSettingsActive() && !settingsLoading && !document.activeElement?.closest?.("#intel-settings")) {
    settingsLoading = fillSettings()
      .catch((error) => text("intel-settings-message", error.message))
      .finally(() => { settingsLoading = null; });
  }
}
window.addEventListener("hashchange", navigate);
window.addEventListener("nexus:view", navigate);
if (window.NexusStore) {
  window.NexusStore.registerPoller("intelligence", () => refreshRadar().catch((error) => text("intel-message", error.message)), 15000, ["intelligence"]);
} else {
  setInterval(() => { if (window.NexusStore.getPage() === "intelligence") refreshRadar().catch((error) => text("intel-message", error.message)); }, 15000);
}
navigate();
