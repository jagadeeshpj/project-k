// Broker (order-permission) settings. Backend owns validation; the token is write-only and never shown back.
import { h, badge, stateMsg } from "/assets/ws/ui.js";

const detail = (j) => (typeof j?.detail === "string" ? j.detail : "Request refused");

async function call(method, path, body) {
  const res = await fetch(`/api/broker-config${path}`, { method, cache: "no-store", headers: { "Content-Type": "application/json" }, body: body && JSON.stringify(body) });
  const json = await res.json().catch(() => null);
  if (!res.ok) throw new Error(detail(json));
  return json;
}

export function mountBrokerConfig(host) {
  const msg = h("div");
  const list = h("ul", { class: "broker-status" });
  const field = (id, label, control) => h("div", { class: "field" }, h("label", { for: id }, label), control);
  const client = h("input", { id: "bc-client", type: "text", autocomplete: "off", maxlength: 40 });
  const token = h("input", { id: "bc-token", type: "password", autocomplete: "off", spellcheck: "false", placeholder: "Leave blank to keep the stored token" });
  const show = h("button", { type: "button", "aria-controls": "bc-token", "aria-pressed": "false", onclick: () => {
    const on = token.type === "password";
    token.type = on ? "text" : "password";
    show.textContent = on ? "Hide" : "Show";
    show.setAttribute("aria-pressed", String(on));
  } }, "Show");
  const product = h("select", { id: "bc-product" }, ["CNC", "MIS"].map((v) => h("option", { value: v }, v)));
  const exchange = h("select", { id: "bc-exchange" }, ["NSE", "BSE"].map((v) => h("option", { value: v }, v)));
  const prefix = h("input", { id: "bc-prefix", type: "text", maxlength: 16 });
  const note = h("textarea", { id: "bc-note", rows: 2, maxlength: 300 });
  const clear = h("button", { type: "button", onclick: () => run(() => call("DELETE", "/token"), "Order token cleared.") }, "Clear token");
  const form = h("form", { onsubmit: (e) => {
    e.preventDefault();
    const body = { client_id: client.value.trim(), product: product.value, exchange: exchange.value, order_tag_prefix: prefix.value.trim(), static_ip_note: note.value };
    if (token.value) body.order_token = token.value;
    run(() => call("PUT", "", body), "Saved. Real trading remains locked.");
  } },
    field("bc-client", "Client ID", client),
    h("div", { class: "field" }, h("label", { for: "bc-token" }, "Order token"), token, show),
    field("bc-product", "Default product", product), field("bc-exchange", "Default exchange", exchange),
    field("bc-prefix", "Order tag prefix", prefix), field("bc-note", "Static IP acknowledgement note", note),
    h("div", { class: "actions" }, h("button", { type: "submit" }, "Save"), clear));

  function render(s) {
    client.value = s.client_id;
    product.value = s.product; exchange.value = s.exchange; prefix.value = s.order_tag_prefix; note.value = s.static_ip_note;
    list.replaceChildren(
      h("li", {}, "Configured ", badge(s.configured ? "yes" : "no", s.configured ? "ok" : "warn")),
      h("li", {}, "Client ID ", badge(s.client_id_set ? "set" : "missing", s.client_id_set ? "ok" : "warn")),
      h("li", {}, "Order token ", badge(s.order_token_set ? "stored" : "missing", s.order_token_set ? "ok" : "warn")),
      s.missing.length ? h("li", {}, `Missing: ${s.missing.join(", ")}`) : null);
  }
  async function run(fn, ok) {
    msg.replaceChildren();
    try {
      render(await fn());
      token.value = "";
      msg.replaceChildren(stateMsg("ok", ok));
    } catch (e) { msg.replaceChildren(stateMsg("error", e.message || "Request failed")); }
  }
  host.replaceChildren(h("section", { "aria-labelledby": "bc-h" }, h("h3", { id: "bc-h" }, "Broker order permission"),
    h("p", {}, "Separate from the read-only market-data token. Saving this does not enable real trading."), list, form, msg));
  const algoHost = h("div", { class: "mode-broker" });
  host.append(algoHost);
  import("/assets/ws/algo-data.js").then((m) => m.mountAlgoData(algoHost)).catch(() => algoHost.replaceChildren(stateMsg("error", "Algo data settings unavailable")));
  call("GET", "").then(render).catch((e) => msg.replaceChildren(stateMsg("error", `Broker settings unavailable: ${e.message}`)));
}
