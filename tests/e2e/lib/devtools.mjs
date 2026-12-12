// Chrome-DevTools-style inspection through Playwright's CDP session (Chromium only, no extra install).
// attach(context, page) before page.goto; then snapshot() any time.
export async function attach(context, page) {
  await context.addInitScript(() => {
    const q = (window.__qaPerf = { lcp: null, cls: 0 });
    try { new PerformanceObserver((l) => { for (const e of l.getEntries()) q.lcp = e.startTime; }).observe({ type: "largest-contentful-paint", buffered: true }); } catch {}
    try { new PerformanceObserver((l) => { for (const e of l.getEntries()) if (!e.hadRecentInput) q.cls += e.value; }).observe({ type: "layout-shift", buffered: true }); } catch {}
  });
  const cdp = await context.newCDPSession(page);
  await cdp.send("Performance.enable");
  let requests = 0;
  page.on("request", () => requests++);
  return {
    cdp,
    requestCount: () => requests,
    async snapshot() {
      const m = Object.fromEntries((await cdp.send("Performance.getMetrics")).metrics.map((x) => [x.name, x.value]));
      const p = await page.evaluate(() => window.__qaPerf);
      return {
        lcpMs: p.lcp == null ? null : Math.round(p.lcp), cls: +p.cls.toFixed(4),
        jsHeapUsedMB: +(m.JSHeapUsedSize / 1048576).toFixed(1), domNodes: m.Nodes, jsEventListeners: m.JSEventListeners,
        layoutCount: m.LayoutCount, scriptDurationS: +m.ScriptDuration.toFixed(2), taskDurationS: +m.TaskDuration.toFixed(2),
      };
    },
  };
}
