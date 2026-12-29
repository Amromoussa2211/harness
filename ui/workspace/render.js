// Render a site in a real browser and report what a visitor can actually see.
//
// The Python intake reads server HTML, which is empty for a JavaScript app. This
// runs the same crawl through Chrome: follow same-origin links, wait for each
// page to settle, and report the rendered headings, forms (with their fields)
// and links. Prints one JSON object; the UI falls back to urllib when node or
// Chrome is missing.

const { chromium } = require('@playwright/test');

const start = process.argv[2];
const maxPages = Number(process.argv[3] || 6);
const device = process.env.QA_DEVICE || '';
const presets = {
  'iphone-13': { viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true },
  'pixel-5': { viewport: { width: 393, height: 851 }, isMobile: true, hasTouch: true },
  'android-360': { viewport: { width: 360, height: 800 }, isMobile: true, hasTouch: true },
};

(async () => {
  if (!start) {
    console.log(JSON.stringify({ ok: false, error: 'no start URL' }));
    return;
  }
  const browser = await chromium.launch({ channel: process.env.PW_CHANNEL || 'chrome' });
  // A signed-in session, when the run has one, so pages behind the login are reachable.
  const statePath = process.env.QA_STORAGE_STATE || '';
  const contextOptions = { ...(presets[device] || {}) };
  if (statePath) {
    try { contextOptions.storageState = statePath; } catch (e) {}
  }
  const context = await browser.newContext(contextOptions);
  const page = await context.newPage();
  const pages = [];
  const seen = new Set();
  const queue = [start];

  while (queue.length && pages.length < maxPages) {
    const url = queue.shift();
    if (seen.has(url)) continue;
    seen.add(url);
    let record = { url, status: null, ok: false, title: '', headings: [], forms: [], links: [] };
    try {
      const response = await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 25000 });
      record.status = response ? response.status() : null;
      await page.waitForLoadState('networkidle', { timeout: 8000 }).catch(() => {});
      await page.waitForTimeout(700);
      const data = await page.evaluate(() => {
        const text = (el) => (el.textContent || '').replace(/\s+/g, ' ').trim();
        const headings = Array.from(document.querySelectorAll('h1,h2,h3'))
          .map((el) => ({ level: el.tagName.toLowerCase(), text: text(el) }))
          .filter((h) => h.text)
          .slice(0, 12);
        const forms = Array.from(document.forms).slice(0, 10).map((form, index) => {
          const labelFor = (el) => {
            const explicit = el.id ? document.querySelector(`label[for="${CSS.escape(el.id)}"]`) : null;
            const wrapping = el.closest('label');
            const aria = el.getAttribute('aria-label');
            const near = el.parentElement ? el.parentElement.querySelector('label') : null;
            return text(explicit || wrapping || near || {}) || (aria || '');
          };
          const fields = Array.from(form.querySelectorAll('input,textarea,select'))
            .filter((el) => !['hidden', 'radio', 'checkbox', 'submit', 'button', 'file', 'range']
              .includes((el.type || '').toLowerCase()))
            .map((el) => ({
              tag: el.tagName.toLowerCase(),
              name: el.name || '',
              id: el.id || '',
              type: (el.type || '').toLowerCase(),
              placeholder: el.placeholder || '',
              label: labelFor(el).slice(0, 60),
            }))
            .slice(0, 15);
          const purpose = (form.getAttribute('name') || form.id || form.getAttribute('action') || '')
            .toLowerCase();
          let kind = 'form';
          if (/login|signin|sign-in|session/.test(purpose) || form.querySelector('input[type="password"]')) kind = 'login';
          else if (/search/.test(purpose) || form.querySelector('input[type="search"]')) kind = 'search';
          else if (/checkout|order|payment|cart/.test(purpose)) kind = 'checkout';
          else if (/signup|register|account/.test(purpose)) kind = 'signup';
          return { index, action: form.getAttribute('action') || '', method: form.getAttribute('method') || 'get', kind, fields };
        });
        const links = Array.from(document.querySelectorAll('a[href]'))
          .map((a) => ({ text: text(a).slice(0, 60), href: a.href }))
          .filter((l) => l.href && !/^(mailto:|tel:|javascript:)/i.test(l.href))
          .slice(0, 60);
        return { title: document.title || '', headings, forms, links };
      });
      record = { ...record, ...data, ok: true };
    } catch (error) {
      record.error = error.message.slice(0, 200);
    }
    pages.push(record);
    const origin = new URL(start).origin;
    for (const link of record.links || []) {
      try {
        const target = new URL(link.href);
        if (target.origin !== origin) continue;
        if (/log-?out|sign-?out|delete|unsubscribe/i.test(target.pathname)) continue;
        if (!seen.has(target.href)) queue.push(target.href);
      } catch { /* ignore malformed */ }
    }
  }

  await browser.close();
  console.log(JSON.stringify({ ok: true, start, pages }));
})().catch((error) => {
  console.log(JSON.stringify({ ok: false, error: error.message.slice(0, 200) }));
});
