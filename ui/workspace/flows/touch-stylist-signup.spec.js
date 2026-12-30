// A real flow, not a page test: sign a new stylist up on Touch, end to end.
//
// Every decision point leaves a screenshot, every step is recorded, and the
// assertion is the outcome the site itself gives: signed in as a stylist, a
// pending-approval state, or the error it shows. If the flow needs something
// the run does not have (a phone that is his to give, a code that is not on
// screen), it stops there and says so rather than inventing it.
const fs = require('fs');
const path = require('path');
const { test: pw_test, expect } = require('@playwright/test');

const BASE = process.env.QA_BASE_URL || 'https://touch-eight-orpin.vercel.app';
const SIGNUP_URL = BASE.replace(/\/$/, '') + '/login?type=stylist';
const PHONE = process.env.QA_FLOW_PHONE || '';
const RUN_ID = process.env.STORY_ID || 'flow';

function evidenceDir() {
  const dir = process.env.QA_EVIDENCE_DIR || 'screenshots';
  try { fs.mkdirSync(dir, { recursive: true }); } catch (e) {}
  return dir;
}

const record = {
  id: 'FLOW-01',
  title: 'sign a new stylist up on Touch',
  status: 'failed',
  steps: [],
  assertions: [],
  screenshot: '',
  durationMs: 0,
  error: '',
};

function save() {
  const dir = evidenceDir();
  const payload = { storyId: RUN_ID, capturedAt: new Date().toISOString(), tests: [record] };
  try {
    fs.writeFileSync(path.join(dir, 'qa-results-flow-' + record.id + '.json'),
      JSON.stringify(payload, null, 2));
  } catch (e) { console.log('could not write the flow record:', e.message); }
}

async function shot(page, name) {
  const file = path.join(evidenceDir(), 'FLOW-01-' + name + '.png');
  try { await page.screenshot({ path: file, fullPage: true }); } catch (e) { return ''; }
  record.steps.push({ action: 'screenshot', detail: file });
  return file;
}

async function settle(page) {
  await page.waitForLoadState('networkidle', { timeout: 8000 }).catch(() => {});
  await page.waitForTimeout(600);
}

async function check(what, expected, fn) {
  let actual = '';
  let passed = false;
  try { actual = await fn(); passed = true; }
  catch (e) { actual = String(e.message || e).slice(0, 240); }
  record.assertions.push({ what, expected, actual, passed });
  if (!passed) throw new Error(what + ': ' + actual);
}

pw_test('FLOW-01: sign a new stylist up on Touch', async ({ page }) => {
  const started = Date.now();
  pw_test.setTimeout(240000);
  try {
    record.steps.push({ action: 'open', detail: SIGNUP_URL });
    await page.goto(SIGNUP_URL, { waitUntil: 'domcontentloaded' });
    await settle(page);
    await check('the stylist sign-up page is the page that opened',
      'a heading asking for the mobile number, and the stylist role offered',
      async () => {
        const body = await page.locator('body').innerText();
        if (!/رقم موبايلك/.test(body)) throw new Error('the page does not ask for a mobile number');
        if (!/كوافيرة حرة/.test(body)) throw new Error('the stylist role is not offered');
        return 'heading and stylist role are on the page';
      });
    await shot(page, '01-form');

    // The way in to a stylist account: the role, then the number.
    const stylist = page.getByRole('radio', { name: 'كوافيرة حرة' });
    await stylist.check({ force: true }).catch(async () => {
      await page.getByText('كوافيرة حرة', { exact: true }).first().click();
    });
    record.steps.push({ action: 'choose', detail: 'the stylist role (كوافيرة حرة)' });
    await check('the stylist role is the one selected',
      'the stylist radio is checked and the customer one is not',
      async () => {
        const on = await page.getByRole('radio', { name: 'كوافيرة حرة' }).isChecked().catch(() => false);
        const customer = await page.getByRole('radio', { name: 'عميلة' }).isChecked().catch(() => false);
        if (!on) throw new Error('the stylist role did not stay selected');
        if (customer) throw new Error('the customer role is also selected');
        return 'stylist selected, customer not selected';
      });
    await shot(page, '02-role-chosen');

    if (!PHONE) {
      record.steps.push({ action: 'stop', detail: 'no phone number was supplied for the new account' });
      record.status = 'blocked';
      record.error = 'needs a phone number that is his to give: no number was supplied (QA_FLOW_PHONE is empty)';
      await shot(page, '03-stopped-no-phone');
      throw new Error(record.error);
    }

    const phoneField = page.getByRole('textbox', { name: 'رقم الموبايل' });
    await phoneField.fill(PHONE);
    record.steps.push({ action: 'type', detail: 'the account phone (' + PHONE.slice(0, 4) + '...)' });
    await check('the phone number is in the field',
      'the field holds the number that was typed',
      async () => {
        const v = (await phoneField.inputValue()).replace(/\s/g, '');
        if (v.replace(/^0/, '') !== PHONE.replace(/\s/g, '').replace(/^0/, '')) {
          throw new Error('the field holds a different number');
        }
        return 'the field holds the number';
      });
    await shot(page, '03-phone-entered');

    const send = page.getByRole('button', { name: /ابعتي الكود|ابعت الكود|send/i }).first();
    await check('the way to ask for the code is on the page', 'a button that sends the code',
      async () => { if (!(await send.count())) throw new Error('no send-code button'); return 'the button is there'; });
    await send.click();
    record.steps.push({ action: 'submit', detail: 'asked the site for the code' });
    await settle(page);
    await shot(page, '04-after-send');

    // This site prints the code on screen instead of sending a message; if it
    // does not, the flow stops here rather than guessing a code.
    // The code sits alone in its own box, six digits with spaces between them.
    // Reading it by "first number on the page" picks up the phone number instead.
    const readCode = async () => page.evaluate(() => {
      const text = (document.body.innerText || '')
        .replace(/[\u00a0\u200e\u200f\u061c\u202a-\u202e]/g, ' ');
      // Six single digits with whitespace between them: how this site prints the code.
      const spaced = text.match(/(?:^|[^\d])(\d)\s+(\d)\s+(\d)\s+(\d)\s+(\d)\s+(\d)(?![\d])/);
      if (spaced) return spaced.slice(1).join('');
      const solid = text.match(/(?:^|[^\d])(\d{6})(?![\d])/);
      if (solid) return solid[1];
      // Last resort: an element whose text is digits only, six of them.
      for (const el of Array.from(document.querySelectorAll('*'))) {
        if (el.children.length) continue;
        const raw = (el.textContent || '').trim();
        const digits = raw.replace(/[^\d]/g, '');
        if (digits.length === 6 && !/[\u0600-\u06ff]/.test(raw)) return digits;
      }
      return '';
    });
    let code = '';
    await check('the site shows the code it expects', 'a six-digit code on screen the run can read',
      async () => {
        for (let attempt = 0; attempt < 12 && !code; attempt += 1) {
          code = await readCode();
          if (!code) await page.waitForTimeout(500);
        }
        if (!code) throw new Error('no six-digit code is shown on the page, so the run has nothing to enter');
        return 'the page shows a six-digit code';
      });

    const boxes = page.locator('input[inputmode="numeric"], input[maxlength="1"]');
    const boxCount = await boxes.count();
    if (boxCount >= 4) {
      for (let i = 0; i < boxCount && i < code.length; i += 1) await boxes.nth(i).fill(code[i]);
      record.steps.push({ action: 'type', detail: 'the code, one digit per box (' + boxCount + ' boxes)' });
    } else {
      const codeField = page.locator('input[type="tel"], input[type="text"]').last();
      await codeField.fill(code);
      record.steps.push({ action: 'type', detail: 'the code into the single code field' });
    }
    await shot(page, '05-code-entered');

    const verify = page.getByRole('button', { name: /تأكيد|تحقق|verify|دخول|متابعة/i }).first();
    if (await verify.count()) { await verify.click(); record.steps.push({ action: 'submit', detail: 'sent the code' }); }
    else { await page.keyboard.press('Enter'); record.steps.push({ action: 'submit', detail: 'sent the code with Enter' }); }
    await settle(page);
    await page.waitForTimeout(1500);
    await shot(page, '06-outcome');

    const outcome = await page.locator('body').innerText();
    const url = page.url();
    record.steps.push({ action: 'land', detail: url });

    await check('the sign-up reached an outcome the site states',
      'a new stylist account, a pending-approval state, or the reason it did not',
      async () => {
        // The customer app has its own tabs; a stylist lands somewhere else. Matching
        // loosely on words like حسابي would call the customer home a stylist home,
        // which is the one thing this flow must never do.
        const pending = /قيد المراجعة|بانتظار الموافقة|pending/i.test(outcome);
        const customerApp = /الحجوزات/.test(outcome) && /المتجر/.test(outcome);
        const stylistApp = /طلباتي|مواعيدي|أعمالي/.test(outcome) && !customerApp;
        const greeting = (outcome.match(/(?:أهلاً|صباح الخير|مساء الخير)[\s\S]{0,4}?\n?([^\n]{2,40})/) || [])[1] || '';
        if (greeting) record.steps.push({ action: 'account', detail: 'the app greets: ' + greeting.trim() });
        if (pending) return 'pending approval: the site says the account is waiting';
        if (customerApp) {
          record.steps.push({ action: 'stop', detail: 'the number already has a customer account, so the site signed in to it instead of creating a stylist' });
          record.status = 'blocked';
          record.error = 'the number already belongs to a customer account' +
            (greeting ? ' (' + greeting.trim() + ')' : '') +
            ', so no stylist account was created: the flow needs a phone number with no account on it';
          throw new Error(record.error);
        }
        if (stylistApp) { record.status = 'passed'; return 'signed in as a stylist at ' + url; }
        throw new Error('no state the run can name: ' + outcome.replace(/\s+/g, ' ').slice(0, 200));
      });

    record.status = 'passed';
    record.screenshot = 'FLOW-01-06-outcome.png';
  } catch (error) {
    record.status = record.status === 'blocked' ? 'blocked' : 'failed';
    record.error = record.error || String(error.message || error).slice(0, 400);
    await shot(page, '99-failure');
    throw error;
  } finally {
    record.durationMs = Date.now() - started;
    save();
  }
});
