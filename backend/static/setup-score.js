const form = document.getElementById("setup-review");
const verdict = document.getElementById("setup-verdict");
const warnings = document.getElementById("setup-warnings");
const details = document.getElementById("setup-details");
const money = new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR" });
let reviewId = 0;

function element(tag, content) {
  const node = document.createElement(tag);
  if (content != null) node.textContent = content;
  return node;
}

function setInstrument(symbol) {
  if (!symbol || !/^(?:BSE:)?[A-Z0-9][A-Z0-9.&_-]{0,48}$/.test(symbol)) return;
  const bse = symbol.startsWith("BSE:");
  form.elements.symbol.value = bse ? symbol.slice(4) : symbol;
  form.elements.exchange.value = bse ? "BSE" : "NSE";
}

window.addEventListener("nexus:view", ({ detail }) => setInstrument(detail.symbol));
setInstrument(new URLSearchParams(location.search).get("symbol"));

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  const id = ++reviewId;
  const values = Object.fromEntries(new FormData(form));
  const price = Math.round(Number(values.entry) * 100);
  const body = { symbol: values.symbol, exchange: values.exchange, side: values.side, entry_price: price };
  verdict.textContent = "Checking source coverage…";
  details.hidden = true;
  form.querySelector("button").disabled = true;
  try {
    const response = await fetch("/api/scanner/setup-score?include_opening_range=true", {
      method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
    const result = await response.json();
    if (id !== reviewId) return;
    if (!response.ok) throw new Error(typeof result.detail === "string" ? result.detail : "Enter a valid setup.");
    const state = result.verdict.replaceAll("_", " ");
    verdict.textContent = result.score == null ? state : `${result.score} / ${result.max_score} · ${state}`;
    const bar = element("progress");
    bar.max = result.max_score;
    bar.value = Math.max(0, result.score || 0);
    bar.hidden = result.score == null;
    bar.setAttribute("aria-label", "Setup quality score");
    bar.className = result.tradeable ? "setup-positive" : result.score >= 4 ? "setup-wait" : "setup-negative";
    const conditions = result.conditions.map((line) => element("p", `${line.name} · ${line.points_awarded ?? "Unavailable"} · ${line.detail}`));
    const range = result.opening_range;
    if (range) conditions.push(element("p", range.high_paise == null ? `Opening range · ${range.reason}`
      : `Opening range · ${range.state.replaceAll("_", " ")} · ${money.format(range.low_paise / 100)} to ${money.format(range.high_paise / 100)}`));
    details.replaceChildren(bar, ...conditions);
    details.hidden = false;
    warnings.textContent = [result.sell_type ? "Long exit review. Existing paper controls apply." : "Setup score is independent of paper authorization.",
      ...result.data_warnings].join(" ");
  } catch (error) { verdict.textContent = error.message; }
  finally { if (id === reviewId) form.querySelector("button").disabled = false; }
});
