// Algo Execution app, read-only market-data route. The token is write-only and never shown back.
import { h, badge, stateMsg } from "/assets/ws/ui.js";

const detail = (j) => (typeof j?.detail === "string" ? j.detail : "Request refused");

async function call(method, path, body) {
  const res = await fetch(`/api/upstox-algo-data${path}`, { method, cache: "no-store", headers: { "Content-Type": "application/json" }, body: body && JSON.stringify(body) });
  const json = await res.json().catch(() => null);
  if (!res.ok) throw new Error(detail(json));
  return json;
}

export function mountAlgoData(host) {
  const msg = h("div", { role: "status" });
  const list = h("ul", { class: "broker-status" });
  const token = h("input", { id: "ad-token", type: "password", autocomplete: "off", spellcheck: "false", placeholder: "Leave blank to keep the stored token" });
  const on = h("input", { id: "ad-enabled", type: "checkbox" });
  const clear = h("button", { type: "button", onclick: () => run(() => call("DELETE", "/token"), "Algo data token cleared.") }, "Clear token");
  const form = h("form", { onsubmit: (e) => {
    e.preventDefault();
    const body = { enabled: on.checked };
    if (token.value) body.token = token.value;
    run(() => call("PUT", "", body), "Saved. Orders remain locked.");
  } },
    h("div", { class: "field" }, h("label", { for: "ad-token" }, "Algo app data token"), token),
    h("div", { class: "field" }, h("label", { for: "ad-enabled" }, "Use for market-data scanning"), on),
    h("div", { class: "actions" }, h("button", { type: "submit" }, "Save"), clear));

  function render(s) {
    on.checked = s.enabled;
    list.replaceChildren(
      h("li", {}, "Token ", badge(s.token_set ? "stored" : "missing", s.token_set ? "ok" : "warn")),
      h("li", {}, "Route ", badge(s.active ? "active" : "off", s.active ? "ok" : "warn")));
  }
  async function run(fn, ok) {
    msg.replaceChildren();
    try {
      render(await fn());
      token.value = "";
      msg.replaceChildren(stateMsg("ok", ok));
    } catch (e) { msg.replaceChildren(stateMsg("error", e.message || "Request failed")); }
  }
  host.replaceChildren(h("section", { "aria-labelledby": "ad-h" }, h("h3", { id: "ad-h" }, "Algo app data route"),
    h("p", {}, "Read-only market data. Orders are locked."), list, form, msg));
  call("GET", "").then(render).catch((e) => msg.replaceChildren(stateMsg("error", `Algo data settings unavailable: ${e.message}`)));
}
