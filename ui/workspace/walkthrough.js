// Record the whole walkthrough in one take, and log what happened when.
//
// The video is the raw material for the narrated Arabic cut: the script drives
// the real UI, records the browser, and writes events.json with the timestamps
// the editor needs to place each narration line.

const fs = require('fs');
const path = require('path');
const { chromium } = require('@playwright/test');

const BASE = process.env.WALK_BASE || 'http://127.0.0.1:8768';
// Leave WALK_TICKET empty unless the ticket's own body is safe to show on camera.
const TICKET = process.env.WALK_TICKET || '';
const SITE = process.env.WALK_SITE || 'https://www.saucedemo.com';
const OUT = process.env.WALK_OUT || '/downloads/walk';
const VIDEO_DIR = path.join(OUT, 'raw');

const started = Date.now();
const events = [];
const mark = (name, extra = {}) => {
  const at = (Date.now() - started) / 1000;
  events.push({ at: Math.round(at * 100) / 100, name, ...extra });
  console.log(`[${at.toFixed(1)}s] ${name}${extra.note ? ' — ' + extra.note : ''}`);
  fs.writeFileSync(path.join(OUT, 'events.json'), JSON.stringify(events, null, 2));
};

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

(async () => {
  fs.mkdirSync(VIDEO_DIR, { recursive: true });
  const browser = await chromium.launch({ channel: 'chrome' });
  const context = await browser.newContext({
    viewport: { width: 1440, height: 900 },
    recordVideo: { dir: VIDEO_DIR, size: { width: 1440, height: 900 } },
  });
  const page = await context.newPage();
  page.on('dialog', (d) => d.accept());

  // 1. the app, cold
  await page.goto(`${BASE}/?theme=dark`, { waitUntil: 'networkidle' });
  await sleep(2500);
  mark('home');

  // 2. projects: the site under test and its saved login
  await page.click('#settingsBtn');
  await sleep(1200);
  await page.locator('#projectsPanel').scrollIntoViewIfNeeded();
  await sleep(3000);
  mark('projects');

  // 3. integrations: ClickUp connected
  await page.locator('#integrationsPanel').scrollIntoViewIfNeeded();
  await sleep(3500);
  mark('integrations');
  await page.click('#drawerClose');
  await sleep(800);

  // 4. a ticket pulled by id
  if (TICKET) {
    await page.click('#ticketTab');
    await sleep(700);
    if (await page.locator('#ticketProvider').isVisible()) {
      await page.selectOption('#ticketProvider', 'clickup');
    }
    await page.fill('#ticketIdInput', TICKET);
    await sleep(600);
    await page.click('#fetchTicketBtn');
    await page.waitForSelector('#ticketPreview:not([hidden])', { timeout: 30000 });
    await sleep(3500);
    mark('ticket', { note: TICKET });
    await page.fill('#ticketUrlInput', SITE);
  } else {
    await page.click('.tab[data-kind="url"]');
    await page.fill('#urlInput', SITE);
  }

  // 5. run it
  await page.click('#startBtn');
  await page.waitForSelector('.runhead', { timeout: 30000 });
  mark('run-started');

  // 6. watch the stages land
  let lastDone = -1;
  const deadline = Date.now() + 32 * 60 * 1000;
  while (Date.now() < deadline) {
    const done = await page.locator('.stage-status.completed').count();
    if (done !== lastDone) {
      mark('stages', { note: `${done} completed` });
      lastDone = done;
    }
    const status = (await page.textContent('.runhead .pill')).trim();
    if (/done|stopped|failed/.test(status)) break;
    await sleep(4000);
  }
  const finalStatus = (await page.textContent('.runhead .pill')).trim();
  mark('run-finished', { note: finalStatus });
  await sleep(1500);

  // 7. one stage open, then the report
  const firstStage = page.locator('.stage-row').nth(2);
  if (await firstStage.count()) {
    await firstStage.click();
    await sleep(4000);
    mark('stage-open');
  }
  await page.locator('.report, #runView').last().scrollIntoViewIfNeeded().catch(() => {});
  await page.evaluate(() => {
    const heading = Array.from(document.querySelectorAll('h3, h2'))
      .find((el) => /final report/i.test(el.textContent || ''));
    if (heading) heading.scrollIntoView({ block: 'start' });
  });
  await sleep(6000);
  mark('report');

  // 8. the downloads
  const download = page.locator('#downloadBtn');
  if (await download.count()) {
    const waitDownload = page.waitForEvent('download', { timeout: 20000 }).catch(() => null);
    await download.click();
    const file = await waitDownload;
    if (file) mark('download', { note: file.suggestedFilename() });
    await sleep(2000);
  }

  // 9. a bad URL is refused, not run
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.click('.tab[data-kind="url"]');
  await page.fill('#urlInput', 'not-a-site');
  await page.click('#startBtn');
  await sleep(2500);
  mark('bad-url');
  const error = await page.locator('#formError').textContent().catch(() => '');
  mark('bad-url-message', { note: (error || '').trim().slice(0, 120) });

  await context.close();
  await browser.close();
  mark('end');
})().catch((error) => {
  mark('error', { note: error.message.slice(0, 200) });
  process.exitCode = 1;
});
