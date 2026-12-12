import { h } from "/assets/ws/ui.js";

// Persistent label next to PAPER MODE; only rendered when the backend reports NEXUS_DEMO_SEED=1.
async function mount() {
  try {
    const res = await fetch("/api/demo-status");
    if (!res.ok || !(await res.json()).demo) return;
  } catch { return; }
  const anchor = document.querySelector(".paper-chip");
  if (!anchor) return;
  const chip = h("span", { class: "demo-chip", role: "status", style: "background:var(--stop);color:var(--on-stop);font:700 12px var(--font-ui);padding:3px 8px;border-radius:var(--radius-sm);letter-spacing:.04em;white-space:nowrap" });
  chip.textContent = "DEMO";
  const more = h("span", { class: "demo-more" });
  more.textContent = " \u2014 SIMULATED DATA";
  chip.append(more);
  anchor.before(chip);
}
mount();
