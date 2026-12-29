const $ = (id) => document.getElementById(id);
const names = { gemini: "Google Gemini", groq: "Groq", openrouter: "OpenRouter", ollama: "Ollama",
  openai: "OpenAI", anthropic: "Anthropic Claude", compatible: "OpenAI-compatible" };
const roles = ["Momentum", "News", "Fundamental Research", "Quantitative", "Critical Review"];
const modeNames = { free: "FREE ONLY", balanced: "BALANCED", quality: "BEST QUALITY" };
const clock = new Intl.DateTimeFormat("en-IN", { timeZone: "Asia/Kolkata", dateStyle: "short", timeStyle: "short" });
const date = (stamp) => stamp ? clock.format(new Date(stamp * 1000)) : "—";
const key = (profile) => `${profile.provider}/${profile.model}`;
const message = (value) => { $("router-message").textContent = value; };
let view;
let discovered = new Map();

function element(tag, label) {
  const result = document.createElement(tag);
  if (label != null) result.textContent = label;
  return result;
}
function option(value, label) {
  const result = element("option", label);
  result.value = value;
  return result;
}
function button(label, handler, accessible = label) {
  const result = element("button", label);
  result.type = "button";
  result.setAttribute("aria-label", accessible);
  result.addEventListener("click", () => Promise.resolve(handler()).catch((error) => message(error.message)));
  return result;
}
async function api(route, method = "GET", body) {
  const options = { method, cache: "no-store" };
  if (body !== undefined) {
    options.headers = { "Content-Type": "application/json" };
    options.body = JSON.stringify(body);
  }
  const response = await fetch("/api/" + route, options);
  const result = await response.json();
  if (!response.ok) throw new Error(typeof result.detail === "string" ? result.detail : "Check the router settings.");
  return result;
}
function definitions(id, values) {
  $(id).replaceChildren(...values.flatMap(([label, value]) => [element("span", label), element("strong", value ?? "—")]));
}
function table(id, headings, rows, empty) {
  if (!rows.length) {
    const description = element("p", empty);
    description.className = "empty";
    $(id).replaceChildren(description);
    return;
  }
  const grid = element("table");
  const top = grid.createTHead().insertRow();
  for (const title of headings) {
    const cell = element("th", title);
    cell.scope = "col";
    top.append(cell);
  }
  const body = grid.createTBody();
  for (const values of rows) {
    const row = body.insertRow();
    for (const value of values) {
      const cell = row.insertCell();
      if (value instanceof Node) cell.append(value);
      else cell.textContent = value ?? "—";
    }
  }
  $(id).replaceChildren(grid);
}
function move(provider, position) {
  const order = view.settings.priority;
  if (position < 0 || position >= order.length) return;
  order.splice(order.indexOf(provider), 1);
  order.splice(position, 0, provider);
  priority();
}
function priority() {
  $("router-priority").replaceChildren(...view.settings.priority.map((provider, index) => {
    const line = element("li");
    line.draggable = true;
    line.addEventListener("dragstart", (event) => event.dataTransfer.setData("text/plain", provider));
    line.addEventListener("dragover", (event) => event.preventDefault());
    line.addEventListener("drop", (event) => {
      event.preventDefault();
      const dragged = event.dataTransfer.getData("text/plain");
      if (view.settings.priority.includes(dragged)) move(dragged, index);
    });
    const label = element("label", names[provider]);
    const enabled = element("input");
    enabled.type = "checkbox";
    enabled.setAttribute("aria-label", "Route to " + names[provider]);
    enabled.checked = !view.settings.providers_disabled.includes(provider);
    enabled.addEventListener("change", () => {
      view.settings.providers_disabled = view.settings.providers_disabled.filter((name) => name !== provider);
      if (!enabled.checked) view.settings.providers_disabled.push(provider);
    });
    label.prepend(enabled);
    const up = button("↑", () => move(provider, index - 1), "Move " + names[provider] + " up");
    const down = button("↓", () => move(provider, index + 1), "Move " + names[provider] + " down");
    up.disabled = index === 0;
    down.disabled = index === view.settings.priority.length - 1;
    line.append(label, up, down);
    return line;
  }));
}
function preferences() {
  $("router-preferences").replaceChildren(...roles.map((role) => {
    const label = element("label", role);
    const select = element("select");
    select.append(option("", "Automatic selection"), ...view.settings.profiles.map((profile) => option(key(profile), key(profile))));
    select.value = view.settings.preferences[role] || "";
    select.addEventListener("change", () => {
      if (select.value) view.settings.preferences[role] = select.value;
      else delete view.settings.preferences[role];
    });
    label.append(select);
    return label;
  }));
}
function edit(profile) {
  for (const [field, value] of Object.entries({ provider: profile.provider, model: profile.model, tier: profile.tier,
    context: profile.context_tokens, daily: profile.daily_requests, input: profile.input_rate, output: profile.output_rate })) {
    $("router-" + field).value = value;
  }
  $("router-enabled").checked = profile.enabled;
  $("router-complex").checked = profile.complex;
  $("router-json").checked = profile.json_mode;
  $("router-model").focus();
}
async function refresh() {
  view = await api("ai-router");
  const config = view.settings;
  $("router-mode").value = config.mode;
  $("router-auto").checked = config.automatic;
  $("router-paid").checked = config.paid_authorized;
  $("router-attempts").value = config.max_attempts;
  $("router-paid").disabled = config.mode === "free";
  $("router-mode-pill").textContent = modeNames[config.mode];
  $("router-readiness").textContent = view.readiness?.join(" ") || "Model eligibility is evaluated against each request’s evidence and budget.";
  priority();
  preferences();
  const models = config.profiles.map((profile) => {
    const metric = view.usage.find((row) => row.provider === profile.provider && row.model === profile.model);
    const rl = view.rate_limits?.[`${profile.provider}/${profile.model}`] || view.rate_limits?.[`${profile.provider}/`];
    const localLeft = `${Math.max(0, profile.daily_requests - (metric?.requests || 0))} / ${profile.daily_requests}`;
    let quotaCell = localLeft;
    if (rl && (rl.remaining_requests != null || rl.remaining_tokens != null)) {
      const parts = [];
      if (rl.remaining_requests != null) parts.push(`${rl.remaining_requests}${rl.limit_requests != null ? ` / ${rl.limit_requests}` : ""} req`);
      if (rl.remaining_tokens != null) parts.push(`${rl.remaining_tokens}${rl.limit_tokens != null ? ` / ${rl.limit_tokens}` : ""} tok`);
      const wrap = element("div");
      const main = element("span", parts.join(" · "));
      const sub = element("small", `Local: ${localLeft}`);
      sub.style.display = "block";
      wrap.append(main, sub);
      quotaCell = wrap;
    }
    const cooldown = view.circuits.filter((row) => row.provider === profile.provider && (!row.model || row.model === profile.model))
      .sort((a, b) => b.blocked_until - a.blocked_until)[0];
    const suspended = cooldown?.blocked_until > Date.now() / 1000;
    const actions = element("div");
    actions.className = "cluster";
    actions.append(button("Edit", () => edit(profile), "Edit " + profile.model),
      button("Test", () => probe({ model: key(profile), agent: profile.complex ? "Critical Review" : "News" }), "Test " + profile.model));
    return [names[profile.provider], profile.model, profile.enabled ? profile.tier : "Disabled", profile.complex ? "Routine and complex" : "Routine",
      metric?.latency_ms == null ? "—" : Math.round(metric.latency_ms) + " ms",
      quotaCell,
      suspended ? cooldown.blocked_until >= 2147483647 ? "Credential action required" : date(cooldown.blocked_until)
        : view.health[profile.provider]?.status || "UNTESTED", actions];
  });
  table("router-models", ["Provider", "Model", "Tier", "Task scope", "Latency", "Quota left (provider / local)", "Health / retry after", "Controls"],
    models, "Discover a provider’s models, then register the model IDs you want to use.");
  definitions("router-assignments", roles.map((role) => {
    const current = view.assignments[role];
    return [role, current ? `${names[current.provider]} · ${current.model} · ${current.latency_ms} ms` : "Idle"];
  }));
  table("router-history", ["Time (IST)", "Agent", "Provider", "Model", "Status", "Reason", "Latency (ms)"],
    view.history.map((row) => [date(row.created), row.agent, names[row.provider], row.model, row.status, row.reason, row.latency_ms]),
    "No model attempts recorded.");
}
async function save(settings) {
  await api("ai-router", "PUT", settings);
  await refresh();
}
async function probe(options) {
  message("Checking eligible models…");
  const { route, excluded_primary: excluded } = await api("ai-router/test", "POST", options);
  await refresh();
  message(`${names[route.provider]} · ${route.model} validated in ${route.latency_ms} ms${excluded ? ` · Primary omitted for this test (${excluded})` : ""}.`);
}

$("router-provider").replaceChildren(...Object.entries(names).map(([value, label]) => option(value, label)));
$("router-provider").addEventListener("change", () => {
  discovered.clear();
  $("router-discovered").replaceChildren();
});
$("router-model").addEventListener("change", () => {
  const metadata = discovered.get($("router-model").value);
  if (!metadata) return;
  if (metadata.context_tokens >= 1024) $("router-context").value = metadata.context_tokens;
  if (metadata.json_mode != null) $("router-json").checked = metadata.json_mode;
  if (metadata.input_rate != null) $("router-input").value = metadata.input_rate;
  if (metadata.output_rate != null) $("router-output").value = metadata.output_rate;
});
$("router-mode").addEventListener("change", () => { $("router-paid").disabled = $("router-mode").value === "free"; });
$("router-settings").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!view) return;
  const mode = $("router-mode").value;
  const paid = mode !== "free" && $("router-paid").checked;
  if (paid && !view.settings.paid_authorized && !await window.nexusConfirm("Allow paid models", "Allow paid models only during a session with positive spending caps?")) return;
  try {
    await save({ ...view.settings, mode, paid_authorized: paid,
      automatic: $("router-auto").checked, max_attempts: $("router-attempts").valueAsNumber });
    message("Routing policy saved.");
  } catch (error) { message(error.message); }
});
$("router-model-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!view) return;
  const profile = { provider: $("router-provider").value, model: $("router-model").value.trim(), tier: $("router-tier").value,
    enabled: $("router-enabled").checked, complex: $("router-complex").checked, json_mode: $("router-json").checked,
    context_tokens: $("router-context").valueAsNumber, daily_requests: $("router-daily").valueAsNumber,
    input_rate: $("router-input").valueAsNumber || 0, output_rate: $("router-output").valueAsNumber || 0 };
  try {
    await save({ ...view.settings, profiles: [...view.settings.profiles.filter((item) => key(item) !== key(profile)), profile] });
    message("Model profile saved.");
  } catch (error) { message(error.message); }
});
$("router-discover").addEventListener("click", async () => {
  const provider = $("router-provider").value;
  try {
    const { models, catalog } = await api(`providers/${provider}/test`, "POST");
    if (provider !== $("router-provider").value) return;
    $("router-discovered").replaceChildren(...models.map((id) => option(id, id)));
    discovered = new Map(catalog.map((item) => [item.id, item]));
    message(`${models.length} model IDs returned by ${names[provider]}.`);
    $("router-model").focus();
  } catch (error) { message(error.message); }
});
$("router-refresh").addEventListener("click", () => refresh().catch((error) => message(error.message)));
$("router-probe").addEventListener("click", () => probe({}).catch((error) => message(error.message)));
$("router-failover").addEventListener("click", () => probe({ skip_primary: true }).catch((error) => message(error.message)));
$("router-reset").addEventListener("click", async () => {
  if (!await window.nexusConfirm("Reset cooldowns", "Reset saved provider cooldowns and allow eligible models to be checked again?")) return;
  try { await api("ai-router/reset", "POST"); await refresh(); message("Cooldowns reset."); }
  catch (error) { message(error.message); }
});
$("router-ollama").addEventListener("click", async () => {
  const gib = (value) => value == null ? "—" : (value / (1024 ** 3)).toFixed(1) + " GiB";
  definitions("router-resources", [["Ollama", "Checking computer…"]]);
  try {
    const { host, installed, loaded, running, error, fits_available_memory: fits } = await api("ai-router/ollama");
    definitions("router-resources", [["Ollama", running ? "Running" : error || "Unavailable"],
      ["Logical CPU cores", host.logical_cpus], ["Available RAM", `${gib(host.ram_available)} / ${gib(host.ram_total)}`],
      ["GPU adapters", host.gpu_adapters.join(", ") || "Unavailable"], ["Disk free", gib(host.disk_free)],
      ["Installed", installed.map((item) => `${item.name} (${gib(item.size)})`).join(", ") || "None detected"],
      ["Fits current free RAM (estimate)", fits.join(", ") || "No installed model identified"],
      ["Loaded", loaded.map((item) => `${item.name} (${gib(item.size_vram)} VRAM)`).join(", ") || "None detected"]]);
  } catch (error) { definitions("router-resources", [["Ollama", error.message]]); }
});
function navigate() {
  if (["ai-router", "usage"].includes(window.NexusStore.getPage())) refresh().catch((error) => message(error.message));
}
window.addEventListener("hashchange", navigate);
navigate();
