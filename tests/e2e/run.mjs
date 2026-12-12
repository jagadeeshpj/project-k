// Usage: node tests/e2e/run.mjs [spec...]   (default: every tests/e2e/specs/*.spec.mjs)
import { readdirSync } from "node:fs";
import { spawnSync } from "node:child_process";
import { join, resolve } from "node:path";

const specs = resolve(import.meta.dirname, "specs");
const files = process.argv.length > 2 ? process.argv.slice(2).map((f) => resolve(f)) : readdirSync(specs).filter((f) => f.endsWith(".spec.mjs")).map((f) => join(specs, f));
if (!files.length) { console.error("no specs found"); process.exit(1); }
let failed = 0;
for (const file of files) {
  console.log("== " + file);
  if (spawnSync(process.execPath, [file], { stdio: "inherit", timeout: Number(process.env.E2E_SPEC_TIMEOUT_MS) || 300000 }).status !== 0) failed++;
}
console.log(failed ? `${failed} spec(s) FAILED` : `${files.length} spec(s) passed`);
process.exit(failed ? 1 : 0);
