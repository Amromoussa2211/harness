// Measure what a real browser sees on each page: time to first byte, largest
// contentful paint, full load, and how many requests the page needed.
//
// Read-only: it navigates and reads the performance timeline. It never clicks,
// types or submits anything. Usage: node perf.js <url> [iterations]
// Prints one JSON object: {ok, pages:[{url,status,ttfb_ms,lcp_ms,load_ms,requests}]}

const { chromium } = require('@playwright/test');

const url = process.argv[2] || '';
const iterations = Math.max(1, Math.min(5, parseInt(process.argv[3] || '3', 10) || 3));

async function measure(context, target) {
  const page = await context.newPage();
  let requests = 0;
  page.on('request', () => { requests += 1; });
  // LCP is only observable, not queryable: collect it from the start of the load.
  await page.addInitScript(() => {
    window.__lcp = 0;
    try {
      new PerformanceObserver((list) => {
        for (const entry of list.getEntries()) window.__lcp = entry.startTime;
      }).observe({ type: 'largest-contentful-paint', buffered: true });
    } catch (e) { /* older browser: no LCP */ }
  });
  const started = Date.now();
  let status = null;
  try {
    const response = await page.goto(target, { waitUntil: 'load', timeout: 45000 });
    status = response ? response.status() : null;
    await page.waitForTimeout(1200); // let LCP settle after load
    const metrics = await page.evaluate(() => {
      const nav = performance.getEntriesByType('navigation')[0] || {};
      const lcp = window.__lcp || null;
      return {
        ttfb: nav.responseStart || null,
        load: nav.loadEventEnd || null,
        domContentLoaded: nav.domContentLoadedEventEnd || null,
        lcp,
        title: document.title || '',
      };
    });
    return {
      url: target,
      status,
      ttfb_ms: metrics.ttfb ? Math.round(metrics.ttfb) : null,
      lcp_ms: metrics.lcp ? Math.round(metrics.lcp) : null,
      load_ms: metrics.load ? Math.round(metrics.load) : Math.round(Date.now() - started),
      dom_content_loaded_ms: metrics.domContentLoaded ? Math.round(metrics.domContentLoaded) : null,
      requests,
      title: metrics.title,
    };
  } catch (error) {
    return { url: target, status, error: String(error.message || error).slice(0, 200), requests };
  } finally {
    await page.close().catch(() => {});
  }
}

function median(values) {
  const clean = values.filter((v) => typeof v === 'number' && v > 0).sort((a, b) => a - b);
  if (!clean.length) return null;
  return clean[Math.floor(clean.length / 2)];
}

(async () => {
  if (!url) {
    console.log(JSON.stringify({ ok: false, error: 'no url given' }));
    return;
  }
  const browser = await chromium.launch({ channel: process.env.PW_CHANNEL || undefined });
  try {
    const context = await browser.newContext(
      process.env.QA_STORAGE_STATE ? { storageState: process.env.QA_STORAGE_STATE } : {});
    const runs = [];
    for (let i = 0; i < iterations; i += 1) {
      runs.push(await measure(context, url));
    }
    const good = runs.filter((r) => !r.error);
    const summary = {
      url,
      iterations,
      status: good.length ? good[0].status : null,
      ttfb_ms: median(good.map((r) => r.ttfb_ms)),
      lcp_ms: median(good.map((r) => r.lcp_ms)),
      load_ms: median(good.map((r) => r.load_ms)),
      requests: median(good.map((r) => r.requests)),
      title: good.length ? good[0].title : '',
      runs,
    };
    if (!good.length) summary.error = runs[0].error || 'the page did not load';
    console.log(JSON.stringify({ ok: good.length > 0, pages: [summary] }));
  } finally {
    await browser.close().catch(() => {});
  }
})();
