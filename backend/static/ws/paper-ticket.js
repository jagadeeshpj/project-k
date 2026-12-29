// Single shared Paper Order Ticket drawer — the ONLY [data-testid="paper-order-ticket"] instance in NEXUS PRO.
// Opened via window event "nexus:open-paper-ticket" (or legacy "nexus:trade-ticket") with detail: { symbol, side, qty }.
// Strictly simulated local paper fills through existing /api/paper-orders/* endpoints. Zero live broker paths.
import { h, badge, stateMsg, fmtNum, fmtMoney, NexusStore } from "/assets/ws/ui.js";

const DEFAULT_TICK_PAISE = 5;
const paise = (v) => (v == null ? null : v / 100);
const fmtPaise = (p) => `${Math.floor(p / 100)}.${String(p % 100).padStart(2, "0")}`;
const resolveTickMeta = (q) => {
  const raw = q?.tick_size ?? q?.microstructure?.tick_size;
  const n = Number(raw);
  if (!Number.isFinite(n) || n <= 0) return { tickPaise: DEFAULT_TICK_PAISE, defaulted: true };
  const scaled = n * 100;
  const rounded = Math.round(scaled);
  if (rounded < 1 || rounded > 10000 || Math.abs(scaled - rounded) > 1e-6) {
    return { tickPaise: DEFAULT_TICK_PAISE, defaulted: true };
  }
  return { tickPaise: rounded, defaulted: Boolean(q?.tick_size_defaulted) };
};
const priceInputToPaise = (raw) => {
  const s = String(raw ?? "").trim();
  if (!s) return null;
  if (!/^\d+(?:\.\d{1,2})?$/.test(s)) return NaN;
  const [whole, frac = ""] = s.split(".");
  return Number(whole) * 100 + Number(frac.padEnd(2, "0"));
};
let dialog = null;
let ctl = null;

function ensureDrawer() {
  if (dialog) return dialog;

  const sym = h("input", { id: "pt-symbol", type: "text", value: "INFY", maxlength: 40, placeholder: "e.g. INFY", "aria-label": "Paper order symbol" });
  const side = h("select", { id: "pt-side", "aria-label": "Paper order side" }, ["BUY", "SELL"].map((v) => h("option", { value: v }, v)));
  const otype = h("select", { id: "pt-type", "aria-label": "Paper order type" }, ["MARKET", "LIMIT", "STOP_LOSS", "TARGET"].map((v) => h("option", { value: v }, v)));
  const qty = h("input", { id: "pt-qty", type: "number", min: "1", max: "10000", value: "1", "aria-label": "Paper order quantity" });
  const lim = h("input", { id: "pt-limit", type: "number", step: "0.05", min: "0.05", placeholder: "Limit ₹", "aria-label": "Limit price" });
  const trg = h("input", { id: "pt-trigger", type: "number", step: "0.05", min: "0.05", placeholder: "Trigger ₹", "aria-label": "Trigger price" });
  const slip = h("input", { id: "pt-slip", type: "number", min: "0", max: "50", value: "5", "aria-label": "Slippage bps" });
  const stop = h("input", { id: "pt-stop", type: "number", step: "0.05", min: "0.05", placeholder: "Stop ₹", "aria-label": "Stop-loss price" });
  const tgt = h("input", { id: "pt-target", type: "number", step: "0.05", min: "0.05", placeholder: "Target ₹", "aria-label": "Target price" });
  const confirmChk = h("input", { id: "pt-manual-confirm", type: "checkbox" });
  const out = h("div", { class: "pt-result", "data-testid": "paper-ticket-output", role: "status", "aria-live": "polite" });
  const tickHint = h("div", { class: "pt-rr", "data-testid": "paper-tick-hint" }, "Tick size: ₹0.05 (default). Backend integer-paise validation is authoritative.");
  const tickWarn = h("div", { class: "pt-result refused", "data-testid": "paper-tick-validation", role: "alert", "aria-live": "polite", hidden: true });
  const rrStrip = h("div", { class: "pt-rr", "data-testid": "paper-rr-strip" }, "Add Stop / Target or click Preview for R:R and breakeven.");
  const depthBox = h("div", { class: "pt-depth", "data-testid": "guardian-depth-card" }, stateMsg("empty", "Open ticket for live quote & depth."));

  const wrap = (lbl, el) => h("label", { class: "pt-field" }, lbl, el);
  const fLim = wrap("Limit ₹", lim);
  const fTrg = wrap("Trigger ₹", trg);
  const tickInputs = [
    ["Limit", lim],
    ["Trigger", trg],
    ["Stop-Loss", stop],
    ["Target", tgt],
  ];

  let reqId = null, lastQuote = null, lastPreview = null, qTimer = null, qSeq = 0;
  let tickPaise = DEFAULT_TICK_PAISE, tickDefaulted = true;

  const submitBtn = h("button", { type: "submit", id: "pt-submit", class: "pt-btn buy", disabled: true }, "Submit Paper BUY");

  const syncTickValidation = () => {
    const stepStr = fmtPaise(tickPaise);
    const msgs = [];
    for (const [label, el] of tickInputs) {
      el.step = stepStr;
      el.min = stepStr;
      const val = el.value.trim();
      const px = priceInputToPaise(val);
      let msg = "";
      if (px !== null) {
        if (!Number.isInteger(px) || px <= 0) {
          msg = `${label} ₹${val} must be a positive price with at most 2 decimals (tick ₹${stepStr}).`;
        } else {
          const rem = px % tickPaise;
          if (rem !== 0) {
            const down = px - rem;
            const up = down + tickPaise;
            msg = `${label} ₹${fmtPaise(px)} is off-tick for ₹${stepStr} tick (nearest valid: ₹${fmtPaise(down)} or ₹${fmtPaise(up)}).`;
          }
        }
      }
      el.setCustomValidity(msg);
      if (msg) {
        el.setAttribute("aria-invalid", "true");
        msgs.push(msg);
      } else {
        el.removeAttribute("aria-invalid");
      }
    }
    form.dataset.tickSize = stepStr;
    tickHint.textContent = `Tick size: ₹${stepStr}${tickDefaulted ? " (default)" : ""} · Backend integer-paise validation is authoritative.`;
    if (msgs.length) {
      tickWarn.hidden = false;
      tickWarn.textContent = msgs.join(" ");
    } else {
      tickWarn.hidden = true;
      tickWarn.textContent = "";
    }
  };

  const renderRR = () => {
    const serverRR = lastPreview?.risk_reward;
    if (serverRR && Number(qty.value) === lastPreview?.quantity && sym.value.trim().toUpperCase() === lastPreview?.symbol) {
      rrStrip.replaceChildren(...[
        h("span", {}, "Breakeven ", h("strong", {}, fmtMoney(serverRR.breakeven_price))),
        serverRR.rr_ratio != null ? h("span", {}, "R:R ", h("strong", { class: serverRR.rr_ratio >= 2 ? "pt-pos" : serverRR.rr_ratio < 1 ? "pt-neg" : "" }, `1:${serverRR.rr_ratio}`)) : null,
        serverRR.max_loss_paise != null ? h("span", {}, "Max risk ", h("strong", { class: "pt-neg" }, fmtMoney(paise(serverRR.max_loss_paise)))) : null,
        serverRR.potential_profit_paise != null ? h("span", {}, "Reward ", h("strong", { class: "pt-pos" }, fmtMoney(paise(serverRR.potential_profit_paise)))) : null,
      ].filter(Boolean));
      return;
    }
    const ref = Number(lim.value) || Number(trg.value) || Number(lastQuote?.microstructure?.ltp) || 0;
    const s = Number(stop.value) || 0, t = Number(tgt.value) || 0, q = Math.max(1, Number(qty.value) || 1);
    const riskSh = ref && s ? Math.abs(ref - s) : 0;
    const rewSh = ref && t ? Math.abs(t - ref) : 0;
    const ratio = riskSh > 0 && rewSh > 0 ? (rewSh / riskSh).toFixed(2) : null;
    rrStrip.replaceChildren(...[
      h("span", {}, "Notional ", h("strong", {}, ref ? fmtMoney(ref * q) : "—")),
      lastQuote?.held_quantity ? h("span", {}, "Held ", h("strong", {}, String(lastQuote.held_quantity))) : null,
      ratio ? h("span", {}, "R:R ", h("strong", {}, `1:${ratio}`)) : null,
    ].filter(Boolean));
  };

  const syncMode = () => {
    const isSell = side.value === "SELL";
    form.dataset.side = side.value;
    submitBtn.textContent = isSell ? "Submit Paper SELL" : "Submit Paper BUY";
    submitBtn.className = `pt-btn ${isSell ? "sell" : "buy"}`;
    submitBtn.disabled = !confirmChk.checked;
    fLim.classList.toggle("is-dim", otype.value !== "LIMIT");
    fTrg.classList.toggle("is-dim", !["STOP_LOSS", "TARGET"].includes(otype.value));
    syncTickValidation();
    renderRR();
  };

  const renderDepth = (q) => {
    if (!q || q.error) {
      depthBox.replaceChildren(stateMsg("unavailable", q?.error ? `Quote unavailable: ${q.error}` : "No quote available."));
      return;
    }
    const m = q.microstructure || {};
    const levels = m.depth_levels || [];
    const pick = (px) => { if (!px) return; otype.value = "LIMIT"; lim.value = Number(px).toFixed(2); reqId = null; lastPreview = null; syncMode(); };
    depthBox.replaceChildren(
      h("div", { class: "pt-depth-head" },
        h("strong", {}, `${q.symbol} · ${q.exchange}`),
        badge(q.data_source || "UNAVAILABLE", q.data_source === "LIVE" ? "pos" : q.data_source === "SIMULATED" ? "info" : "warn")),
      h("div", { class: "pt-depth-meta" },
        h("div", {}, h("span", {}, "LTP"), h("strong", {}, m.ltp != null ? fmtMoney(m.ltp) : "—")),
        h("div", {}, h("span", {}, "Spread"), h("strong", {}, m.spread_bps != null ? `${m.spread_bps} bps` : "—")),
        h("div", {}, h("span", {}, "Free Cash"), h("strong", {}, fmtMoney(paise(q.available_cash_paise)))),
        h("div", {}, h("span", {}, "Held Qty"), h("strong", {}, String(q.held_quantity ?? 0))),
        h("div", {}, h("span", {}, "Volume"), h("strong", {}, m.volume != null ? m.volume.toLocaleString("en-IN") : "—")),
        h("div", {}, h("span", {}, "Circuits"), h("strong", {}, m.lower_circuit && m.upper_circuit ? `${fmtNum(m.lower_circuit, 0)}–${fmtNum(m.upper_circuit, 0)}` : "—"))),
      levels.length ? h("table", { class: "pt-depth-table" },
        h("thead", {}, h("tr", {}, h("th", {}, "Bid Qty"), h("th", {}, "Bid"), h("th", {}, "Ask"), h("th", {}, "Ask Qty"))),
        h("tbody", {}, levels.map((l) => h("tr", {},
          h("td", {}, l.bid_qty ? l.bid_qty.toLocaleString("en-IN") : "—"),
          h("td", {}, l.bid_price ? h("button", { type: "button", class: "pt-depth-px", onclick: () => pick(l.bid_price) }, fmtNum(l.bid_price)) : "—"),
          h("td", {}, l.ask_price ? h("button", { type: "button", class: "pt-depth-px", onclick: () => pick(l.ask_price) }, fmtNum(l.ask_price)) : "—"),
          h("td", {}, l.ask_qty ? l.ask_qty.toLocaleString("en-IN") : "—")))))
        : stateMsg("empty", "No depth levels supplied by feed."),
    );
  };

  const fetchQuote = async () => {
    const s = sym.value.trim().toUpperCase();
    if (!s) return;
    const seq = ++qSeq;
    try {
      const res = await fetch(`/api/paper-orders/quote/${encodeURIComponent(s)}`, { cache: "no-store" });
      const j = await res.json().catch(() => ({}));
      if (seq !== qSeq) return;
      if (!res.ok) throw new Error(typeof j.detail === "string" ? j.detail : "Quote unavailable");
      lastQuote = j;
      ({ tickPaise, defaulted: tickDefaulted } = resolveTickMeta(j));
      renderDepth(j);
      syncTickValidation();
      renderRR();
    } catch (e) {
      if (seq !== qSeq) return;
      lastQuote = null;
      tickPaise = DEFAULT_TICK_PAISE;
      tickDefaulted = true;
      renderDepth({ error: e.message });
      syncTickValidation();
    }
  };
  const queueQuote = () => { clearTimeout(qTimer); qTimer = setTimeout(fetchQuote, 250); };

  const addQty = (d) => { qty.value = String(Math.max(1, Math.min(10000, (Number(qty.value) || 0) + d))); reqId = null; renderRR(); };
  const setMax = () => {
    if (side.value === "SELL" && lastQuote?.held_quantity > 0) { qty.value = String(lastQuote.held_quantity); reqId = null; renderRR(); return; }
    const px = Number(lim.value) || Number(lastQuote?.microstructure?.ltp) || 0;
    const budget = Math.min(Math.max(0, lastQuote?.available_cash_paise || 0), lastQuote?.buy_cap_paise || 0) / 100;
    if (px > 0 && budget > 0) { qty.value = String(Math.max(1, Math.floor((budget * 0.995) / px))); reqId = null; renderRR(); }
  };

  const payload = (withId = false) => {
    const p = {
      symbol: sym.value.trim().toUpperCase(),
      side: side.value,
      order_type: otype.value,
      quantity: Number(qty.value) || 1,
      slippage_bps: Number(slip.value) || 0,
    };
    if (lim.value) p.limit_price = Number(lim.value);
    if (trg.value) p.trigger_price = Number(trg.value);
    if (stop.value) p.stop_price = Number(stop.value);
    if (tgt.value) p.target_price = Number(tgt.value);
    if (withId) { reqId ??= crypto.randomUUID(); p.request_id = reqId; }
    return p;
  };

  const previewBtn = h("button", { type: "button", id: "pt-preview", class: "pt-btn", onclick: async () => {
    out.className = "pt-result";
    out.textContent = "Previewing…";
    try {
      const res = await fetch("/api/paper-orders/preview", { method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload(false)) });
      const j = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(typeof j.detail === "string" ? j.detail : "Preview refused");
      lastPreview = j;
      out.textContent = `${j.action} · ${j.data_source} · Est fill ${fmtMoney(j.estimated_fill_price)} · Slippage ${j.slippage_bps} bps · Fees ${fmtMoney(paise(j.fees_paise))} · Net ${fmtMoney(paise(j.net_paise))}${j.reason ? ` · ${j.reason}` : ""}`;
      renderRR();
    } catch (e) { out.className = "pt-result refused"; out.textContent = e.message; }
  } }, "Preview");

  const form = h("form", {
    "data-testid": "paper-order-ticket",
    "data-side": "BUY",
    class: "pt-form",
    onsubmit: async (e) => {
      e.preventDefault();
      if (!confirmChk.checked) { out.className = "pt-result refused"; out.textContent = "Tick manual confirmation before submitting."; return; }
      out.className = "pt-result";
      out.textContent = "Submitting simulated paper order…";
      submitBtn.disabled = true;
      let keepConfirm = false;
      try {
        const body = payload(true);
        let res = await fetch("/api/paper-orders", { method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
        let j = await res.json().catch(() => ({}));
        if (!res.ok && res.status === 409 && j.detail?.code === "EMERGENCY_STOP_CONFIRM_REQUIRED") {
          const stop = j.detail;
          const message = `${stop.message} ${body.side} ${stop.quantity} ${stop.symbol}; you hold ${stop.held}.`;
          const sell = window.nexusConfirm
            ? await window.nexusConfirm("Emergency Stop: sell or hold?", message, { cancel: "Hold", confirm: "Sell" })
            : false;
          if (!sell) {
            keepConfirm = true;
            reqId = null;
            out.className = "pt-result refused";
            out.textContent = "Position held. No order sent.";
            return;
          }
          res = await fetch("/api/paper-orders", { method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ ...body, emergency_exit_confirmed: true }) });
          j = await res.json().catch(() => ({}));
        }
        if (!res.ok) throw new Error(typeof j.detail === "string" ? j.detail : j.detail?.message || "Order rejected");
        reqId = null;
        confirmChk.checked = false;
        out.className = "pt-result ok";
        const fillInfo = j.fills?.length ? ` · Last fill ₹${fmtNum(j.fills.at(-1).price)}` : "";
        out.textContent = `PAPER ORDER ${j.state} · ${j.side} ${j.filled_quantity}/${j.quantity} ${j.symbol} (${j.order_type})${fillInfo}${j.reason ? ` · ${j.reason}` : ""}`;
        window.dispatchEvent(new CustomEvent("nexus:paper-order-updated", { detail: j }));
        fetchQuote();
      } catch (err) {
        reqId = null;
        out.className = "pt-result refused";
        out.textContent = err.message;
        window.dispatchEvent(new CustomEvent("nexus:paper-order-updated"));
      } finally {
        syncMode();
        if (keepConfirm) submitBtn.focus();
      }
    },
  },
    h("div", { class: "pt-grid" },
      wrap("Symbol", sym),
      wrap("Side", side),
      wrap("Order Type", otype),
      wrap("Quantity", qty),
      fLim,
      fTrg,
      wrap("Stop-Loss ₹", stop),
      wrap("Target ₹", tgt),
      wrap("Slippage (bps)", slip)),
    h("div", { class: "pt-presets" },
      "Quick qty:",
      h("button", { type: "button", onclick: () => addQty(1) }, "+1"),
      h("button", { type: "button", onclick: () => addQty(5) }, "+5"),
      h("button", { type: "button", onclick: () => addQty(10) }, "+10"),
      h("button", { type: "button", onclick: setMax }, "Max")),
    tickHint,
    tickWarn,
    rrStrip,
    h("label", { class: "pt-confirm-row" },
      confirmChk,
      "I confirm this is a local simulated PAPER order. Real broker execution is permanently locked."),
    h("div", { class: "pt-actions" }, previewBtn, submitBtn),
    out);

  form.addEventListener("input", () => { reqId = null; lastPreview = null; syncMode(); });
  form.addEventListener("change", () => { reqId = null; lastPreview = null; syncMode(); });
  sym.addEventListener("input", queueQuote);

  dialog = h("dialog", { id: "paper-order-drawer", class: "pt-drawer", "aria-labelledby": "pt-title" },
    h("div", { class: "pt-shell" },
      h("header", {},
        h("h2", { id: "pt-title" }, "Paper Order Ticket"),
        badge("PAPER ORDER · SIMULATED FILL", "info"),
        badge("REAL BROKER LOCKED", "warn"),
        h("button", { type: "button", class: "pt-btn pt-close", "aria-label": "Close paper order ticket", onclick: () => dialog.close() }, "Close")),
      h("div", { class: "pt-body" },
        h("div", { class: "pt-desk" }, form, depthBox))));

  document.body.append(dialog);
  ctl = {
    open(detail = {}) {
      const s = detail.symbol || NexusStore.get("symbol") || sym.value || "INFY";
      sym.value = String(s).trim().toUpperCase();
      if (detail.side) side.value = detail.side;
      if (detail.qty) qty.value = String(detail.qty);
      confirmChk.checked = false;
      reqId = null;
      lastPreview = null;
      out.className = "pt-result";
      out.textContent = "";
      syncMode();
      if (!dialog.open) dialog.showModal();
      fetchQuote();
    },
  };
  return dialog;
}

export function openPaperOrderTicket(detail = {}) {
  ensureDrawer();
  ctl.open(detail);
}

window.addEventListener("nexus:open-paper-ticket", (e) => openPaperOrderTicket(e.detail || {}));
window.addEventListener("nexus:trade-ticket", (e) => openPaperOrderTicket(e.detail || {}));
window.NexusPaperTicket = { open: openPaperOrderTicket };
