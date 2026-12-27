import { mkdir } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";

const SCREENSHOT_ROOT = process.env.NEXUS_E2E_SCREENSHOT_DIR || join(tmpdir(), "nexus-e2e-screenshots");

export const VIEWPORTS = {
  "1366x768": { width: 1366, height: 768 },
  "1920x1080": { width: 1920, height: 1080 },
  "390x844": { width: 390, height: 844 },
};
// Same 7 sizes and file names as the W0 baseline (VISUAL_VERIFICATION.md). Scaled entries are CSS sizes (the
// 1366x768 screen at 125%/150%) and carry deviceScaleFactor: pass it to browser.newContext({ viewport: {width, height}, deviceScaleFactor }) when using them.
export const ALL_VIEWPORTS = {
  ...VIEWPORTS,
  "1280x720": { width: 1280, height: 720 },
  "2560x1440": { width: 2560, height: 1440 },
  "1366x768-125pct": { width: 1093, height: 614, deviceScaleFactor: 1.25 },
  "1366x768-150pct": { width: 911, height: 512, deviceScaleFactor: 1.5 },
};

export function collectConsole(page) {
  const out = { errors: [], warnings: [], failedRequests: [] };
  page.on("console", (m) => {
    if (m.type() === "error") out.errors.push(m.text());
    else if (m.type() === "warning") out.warnings.push(m.text());
  });
  page.on("pageerror", (e) => out.errors.push(e.message));
  page.on("requestfailed", (r) => out.failedRequests.push(`${r.method()} ${r.url()} ${r.failure()?.errorText}`));
  page.on("response", (r) => { if (r.status() >= 400) out.failedRequests.push(`${r.status()} ${r.url()}`); });
  return out;
}

export async function assertNoOverflow(page) {
  const { scrollWidth, innerWidth } = await page.evaluate(() => ({ scrollWidth: document.documentElement.scrollWidth, innerWidth: window.innerWidth }));
  if (scrollWidth > innerWidth) throw new Error(`horizontal overflow: scrollWidth ${scrollWidth} > innerWidth ${innerWidth}`);
}

export async function shot(page, wave, lane, name, viewport) {
  if (!ALL_VIEWPORTS[viewport]) throw new Error(`shot: unknown viewport key ${JSON.stringify(viewport)}; use one of ${Object.keys(ALL_VIEWPORTS).join(", ")}`);
  const dir = join(SCREENSHOT_ROOT, wave, lane);
  await mkdir(dir, { recursive: true });
  const path = join(dir, `${name}-${viewport}.png`);
  await page.screenshot({ path });
  return path;
}
