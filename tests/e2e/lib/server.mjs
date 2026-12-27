import { spawn, execFile } from "node:child_process";
import { existsSync, mkdtempSync, rmSync } from "node:fs";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import { join, resolve, sep } from "node:path";
import { setTimeout as delay } from "node:timers/promises";

const root = resolve(import.meta.dirname, "..", "..", "..");
const RESERVED = new Set([8001, 8765, 8766, 8767]);
let child, tempDir;

function python() {
  if (process.env.NEXUS_TEST_PYTHON) return process.env.NEXUS_TEST_PYTHON;
  // worktrees keep the venv in the main checkout next to them
  for (const base of [root, join(root, "..", "project-k-main")]) {
    const candidate = join(base, ".venv", "Scripts", "python.exe");
    if (existsSync(candidate)) return candidate;
  }
  return join(".venv", "Scripts", "python.exe");
}

function portFree(port) {
  return new Promise((ok) => {
    const probe = createServer();
    probe.once("error", () => ok(false));
    probe.listen(port, "127.0.0.1", () => probe.close(() => ok(true)));
  });
}

export async function startServer({ port, db, demo = false, news = false, shortlist = false, env = {} } = {}) {
  if (!Number.isInteger(port) || RESERVED.has(port)) throw new Error(`refusing port ${port}`);
  if (child) throw new Error("server already started");
  if (db && !resolve(db).toLowerCase().startsWith(resolve(tmpdir()).toLowerCase() + sep)) throw new Error(`refusing a database outside the temp dir: ${db}`);
  if (!(await portFree(port))) throw new Error(`port ${port} is already in use`);
  // the temp dir (DB + redirected credential dir) is removed after the child exits
  if (!db) { tempDir = mkdtempSync(join(tmpdir(), "nexus-e2e-")); db = join(tempDir, "paper.db"); }
  const args = [join(root, "scripts", "e2e_server.py"), "--port", String(port), "--db", db];
  child = spawn(python(), args, { cwd: root, windowsHide: true, env: { ...process.env, ...(demo ? { NEXUS_DEMO_SEED: "1" } : {}), ...(news ? { NEXUS_NEWS_FIXTURES: "1" } : {}), ...(shortlist ? { NEXUS_SHORTLIST_FIXTURES: "1" } : {}), ...env } });
  let logs = "", failure;
  for (const stream of [child.stdout, child.stderr]) stream.on("data", (c) => { logs = (logs + c).slice(-3500); });
  child.on("error", (e) => { failure = e; });
  const url = `http://127.0.0.1:${port}`;
  // seeding the synthetic universe takes a while; importing backend.app is slow under CPU contention: E2E_START_TIMEOUT_MS overrides
  const deadline = Date.now() + Math.max(Number(process.env.E2E_START_TIMEOUT_MS) || 90000, shortlist ? 240000 : 0);
  while (Date.now() < deadline) {
    if (failure) throw failure;
    if (child.exitCode !== null) throw new Error("E2E server exited early\n" + logs);
    const r = await fetch(url + "/api/health", { signal: AbortSignal.timeout(1000) }).catch(() => null);
    if (r?.ok) {
      if (child.exitCode !== null) throw new Error("health answered but the E2E server child is not running\n" + logs);
      return url;
    }
    await delay(200);
  }
  await stopServer();
  throw new Error("E2E server did not start\n" + logs);
}

// SQLite/WAL handles can linger a moment after the child dies on Windows: retry instead of failing the spec on EPERM/EBUSY.
export function removeDir(dir) {
  try { rmSync(dir, { recursive: true, force: true, maxRetries: 20, retryDelay: 250 }); } catch {}
}

export async function stopServer() {
  const proc = child, dir = tempDir;
  child = tempDir = undefined;
  if (proc?.pid && proc.exitCode === null && proc.signalCode === null) {
    const stopped = new Promise((r) => proc.once("exit", r));
    if (process.platform === "win32") {
      await new Promise((r) => execFile("taskkill.exe", ["/PID", String(proc.pid), "/T", "/F"], { windowsHide: true }, () => r()));
    } else proc.kill("SIGTERM");
    await Promise.race([stopped, delay(10000)]);
  }
  if (dir) removeDir(dir);
}
