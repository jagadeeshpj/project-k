import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
let source;
try { source = require("fs").readFileSync(require.resolve("axe-core/axe.min.js"), "utf8"); } catch { source = null; }

// Returns { skipped, message } when axe-core is not installed, else { violations }.
export async function runAxe(page, options = {}) {
  if (!source) return { skipped: true, message: "axe-core not installed (npm install --no-save axe-core); a11y check skipped", violations: [] };
  await page.evaluate(source);
  const result = await page.evaluate((opts) => window.axe.run(document, opts), options);
  return { skipped: false, violations: result.violations.map((v) => ({ id: v.id, impact: v.impact, nodes: v.nodes.length })) };
}

// Throws on skipped axe (unless E2E_ALLOW_NO_AXE=1) and on violations of the given impacts.
export function assertNoAxeViolations(result, { impacts = ["critical", "serious"] } = {}) {
  if (result.skipped) {
    if (process.env.E2E_ALLOW_NO_AXE === "1") return;
    throw new Error(result.message + " (set E2E_ALLOW_NO_AXE=1 to allow)");
  }
  const bad = result.violations.filter((v) => impacts.includes(v.impact));
  if (bad.length) throw new Error("axe violations: " + JSON.stringify(bad));
}
