const $ = (id) => document.getElementById(id);
const count = new Intl.NumberFormat("en-IN", { maximumFractionDigits: 2 });
const when = new Intl.DateTimeFormat("en-IN", { timeZone: "Asia/Kolkata", dateStyle: "medium", timeStyle: "short" });
const shown = (value) => value == null || value === "" ? "Unavailable" : typeof value === "number" ? count.format(value) : value;
const rupees = (value) => value > 0 ? `₹${count.format(value)}` : "Unavailable";

function element(tag, value) {
  const node = document.createElement(tag);
  node.textContent = shown(value);
  return node;
}

function reference(text, url) {
  const node = element("a", text);
  node.href = url;
  node.target = "_blank";
  node.rel = "noopener noreferrer";
  return node;
}

async function request(path, body, method = "POST") {
  const response = await fetch(`/api/investment/${path}`, { cache: "no-store",
    ...(body ? { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) } : {}) });
  const data = await response.json();
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "The request could not be completed.");
  return data;
}

function table(id, headings, rows) {
  if (!rows.length) { $(id).replaceChildren(element("p", "No matching records were returned.")); return; }
  const grid = document.createElement("table");
  const head = grid.createTHead().insertRow();
  for (const label of headings) {
    const column = element("th", label);
    column.scope = "col";
    head.append(column);
  }
  const tbody = grid.createTBody();
  for (const row of rows) {
    const tr = tbody.insertRow();
    for (const value of row) {
      const cell = tr.insertCell();
      if (value instanceof Node) cell.append(value);
      else cell.textContent = shown(value);
    }
  }
  $(id).replaceChildren(grid);
}

$("investment-financial-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const status = $("investment-financial-status");
  const panel = $("investment-financial-panel");
  const symbol = $("investment-symbol").value.trim().toUpperCase();
  event.submitter.disabled = true;
  status.textContent = "Retrieving reported company financials…";
  panel.hidden = true;
  try {
    const frequency = $("investment-frequency").value;
    const data = await request(`financials/${encodeURIComponent(symbol)}?frequency=${frequency}`);
    const sources = Object.entries(data.sources).map(([name, value]) => `${name.replaceAll("-", " ")} · ${value.status.toLowerCase()}`);
    status.textContent = (data.rows.length ? data.limitations : "No usable financial statements were returned.") + " " + sources.join(" / ");
    $("investment-financial-title").textContent = `${symbol} · ${data.isin}`;
    const keys = [["Period ending", "period_ending"], ["Revenue ₹cr", "revenue_cr"], ["Revenue YoY %", "revenue_yoy_pct"],
      ["Net profit ₹cr", "net_profit_cr"], ["Profit YoY %", "earnings_yoy_pct"], ["Operating margin %", "operating_margin_pct"], ["Net margin %", "net_margin_pct"]];
    if (frequency === "yearly") keys.push(["Diluted EPS ₹", "diluted_eps"], ["Operating cash flow ₹cr", "operating_cash_flow_cr"],
      ["Cash conversion %", "profit_to_cash_conversion_pct"], ["Assets ₹cr", "total_assets_cr"], ["Liabilities ₹cr", "total_liabilities_cr"]);
    table("investment-financial-grid", keys.map(([label]) => label), data.rows.map((row) => keys.map(([, key]) => row[key])));
    panel.hidden = !data.rows.length;
  } catch (error) { status.textContent = error.message; }
  finally { event.submitter.disabled = false; }
});

let ipoPage = 1;
async function details(slug) {
  const { record, retrieved_at: retrieved } = await request(`ipos/${encodeURIComponent(slug)}`);
  $("investment-ipo-name").textContent = record.company_name;
  const fields = [["Retrieved (IST)", when.format(new Date(retrieved * 1000))], ["Exchange", record.listing_exchange],
    ["Issue size (₹ crore)", record.issue_size], ["Price band", band(record)], ["Lot size", record.lot_size],
    ["Minimum bid at cap", rupees(record.minimum_bid_at_cap)], ["Registrar", record.registrar?.name],
    ["Aggregate subscription", subscriptions(record)], ["Listing price", rupees(record.listing_price)],
    ...Object.entries(record.timeline || {}).map(([key, value]) => [key.replaceAll("_", " ").replace(/^./, (character) => character.toUpperCase()), value])];
  $("investment-ipo-facts").replaceChildren(...fields.flatMap(([name, value]) => [element("span", name), element("strong", value)]));
  const references = [reference("Upstox source", "https://upstox.com/developer/api-documentation/get-ipo-details/")];
  for (const [key, value] of Object.entries(record.prospectuses)) references.push(reference(key === "rhp_url" ? "Red herring prospectus" : "Draft prospectus", value));
  if (record.registrar?.website) references.push(reference("Registrar website", record.registrar.website));
  $("investment-ipo-sources").replaceChildren(...references);
  $("investment-ipo-detail").hidden = false;
  $("investment-ipo-detail").scrollIntoView({ block: "nearest" });
}

function band(record) {
  return record.minimum_price > 0 && record.maximum_price > 0 ? `${rupees(record.minimum_price)} – ${rupees(record.maximum_price)}` : "Unavailable";
}

function subscriptions(record) {
  return record.total_subscription == null || record.status === "upcoming" ? "Unavailable" : `${record.total_subscription}×${record.status === "open" ? " · provisional" : " · reported"}`;
}

async function ipos(page) {
  const feedback = $("investment-ipo-status");
  const submit = $("investment-ipo-form").querySelector("button");
  for (const button of [submit, $("investment-ipo-prev"), $("investment-ipo-next")]) button.disabled = true;
  feedback.textContent = "Retrieving read-only IPO records…";
  $("investment-ipo-detail").hidden = true;
  $("investment-ipo-panel").hidden = true;
  try {
    const params = new URLSearchParams({ status: $("investment-ipo-stage").value, page });
    if ($("investment-ipo-type").value) params.set("issue_type", $("investment-ipo-type").value);
    const data = await request(`ipos?${params}`);
    ipoPage = page;
    table("investment-ipo-grid", ["Company", "Market", "Stage", "Price band", "Bidding opens", "Bidding closes", "Aggregate subscription", "Issue details"],
      data.rows.map((row) => {
        const button = element("button", "Details");
        button.type = "button";
        button.addEventListener("click", () => details(row.id).catch((error) => { feedback.textContent = error.message; }));
        return [row.company_name, row.issue_type === "sme" ? "SME" : row.issue_type === "regular" ? "Mainboard" : null,
          row.status, band(row), row.bidding_start_date, row.bidding_end_date, subscriptions(row), button];
      }));
    feedback.textContent = `Page ${page} · ${data.rows.length} records · Upstox snapshot ${when.format(new Date(data.retrieved_at * 1000))} IST`;
    $("investment-ipo-panel").hidden = false;
    $("investment-ipo-prev").disabled = page <= 1;
    $("investment-ipo-next").disabled = data.rows.length < 30 || page >= 100;
  } catch (error) { feedback.textContent = error.message; }
  finally { submit.disabled = false; }
}

$("investment-ipo-form").addEventListener("submit", (event) => { event.preventDefault(); ipos(1); });
$("investment-ipo-prev").addEventListener("click", () => ipos(ipoPage - 1));
$("investment-ipo-next").addEventListener("click", () => ipos(ipoPage + 1));
$("investment-ipo-close").addEventListener("click", () => { $("investment-ipo-detail").hidden = true; });
const launch = new URLSearchParams(location.search);
$("investment-symbol").value = launch.get("company") || "";
if (launch.get("ipo") === "listed") {
  $("investment-ipo-stage").value = "listed";
  if (window.NexusStore.getPage() === "investment") ipos(1);
}

async function ipoSettings() {
  if (window.NexusStore.getPage() !== "investment") return;
  const status = $("investment-ipo-background");
  try {
    const { settings, report } = await request("settings");
    $("investment-refresh-minutes").value = settings.refresh_minutes;
    $("investment-stage-pages").value = settings.stage_pages;
    $("investment-auto-ipo").value = settings.enabled ? "enabled" : "off";
    if (report.checked_at) {
      const stages = Object.entries(report.stages).map(([stage, data]) => `${stage} ${data.observations}${data.complete ? "" : " observed"}`);
      const errors = Object.entries(report.errors).map(([stage, error]) => `${stage} · ${error}`);
      status.textContent = `${when.format(new Date(report.checked_at * 1000))} IST · ${[...stages, ...errors].join(" / ")}`;
    }
  } catch (error) { status.textContent = error.message; }
}

$("investment-settings-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  event.submitter.disabled = true;
  try {
    await request("settings", { enabled: $("investment-auto-ipo").value === "enabled",
      refresh_minutes: $("investment-refresh-minutes").valueAsNumber, stage_pages: $("investment-stage-pages").valueAsNumber }, "PUT");
    $("investment-ipo-background").textContent = "IPO discovery settings saved.";
  } catch (error) { $("investment-ipo-background").textContent = error.message; }
  finally { event.submitter.disabled = false; }
});
addEventListener("hashchange", ipoSettings);
ipoSettings();

$("investment-scenario-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const status = $("investment-scenario-status");
  const results = $("investment-scenario-results");
  results.hidden = true;
  event.submitter.disabled = true;
  try {
    const data = await request("earnings-scenario", { months: Number($("investment-horizon").value),
      entry_pe: $("investment-pe-entry").valueAsNumber, exit_pe: $("investment-pe-exit").valueAsNumber,
      annual_eps_growth_pct: $("investment-eps-growth").valueAsNumber });
    const values = [["Price multiple", `${count.format(data.price_multiple)}×`], ["Price return", `${count.format(data.price_return_pct)}%`],
      ["Annualized price return", `${count.format(data.annualized_price_return_pct)}%`],
      ...Object.entries(data.required_annual_eps_growth_pct).map(([target, growth]) => [`Annual EPS growth for ${target}×`, `${count.format(growth)}%`])];
    results.replaceChildren(...values.flatMap(([key, value]) => [element("span", key), element("strong", value)]));
    results.hidden = false;
    status.textContent = data.limitations;
  } catch (error) { status.textContent = error.message; }
  finally { event.submitter.disabled = false; }
});
