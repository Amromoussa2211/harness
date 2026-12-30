// Sign in to the project's site once and keep the session for the test run.
//
// The UI calls this before the execution stage when a project has credentials.
// It writes a Playwright storage state file and prints one JSON line, so the
// run can say plainly whether the login worked.

const fs = require('fs');
const path = require('path');
const { chromium } = require('@playwright/test');

function report(result) {
  console.log(JSON.stringify(result));
}

(async () => {
  const base = process.env.QA_BASE_URL || '';
  const username = process.env.QA_LOGIN_USERNAME || '';
  const password = process.env.QA_LOGIN_PASSWORD || '';
  const token = process.env.QA_AUTH_TOKEN || '';
  const outDir = process.env.QA_AUTH_DIR || path.join(__dirname, '.auth');

  if (!base) {
    report({ ok: false, reason: 'the project has no base URL' });
    return;
  }
  if (!username && !password && !token) {
    report({ ok: false, reason: 'the project has no credentials saved' });
    return;
  }

  const browser = await chromium.launch({ channel: process.env.PW_CHANNEL || undefined });
  try {
    const context = await browser.newContext();
    if (token && !password) {
      // A token project: send it as a bearer header on every request.
      await context.setExtraHTTPHeaders({ Authorization: `Bearer ${token}` });
      await fs.promises.mkdir(outDir, { recursive: true });
      const state = await context.storageState();
      await fs.promises.writeFile(path.join(outDir, 'state.json'), JSON.stringify(state));
      report({ ok: true, reason: 'token attached to every request', url: base });
      return;
    }

    const page = await context.newPage();
    const loginUrl = process.env.QA_LOGIN_URL || base;
    await page.goto(loginUrl, { waitUntil: 'domcontentloaded', timeout: 30000 });

    // Hosted logins (Auth0, Okta, Entra) redirect before any field exists: the app
    // loads, then sends the browser to the identity provider. Wait for the form
    // instead of deciding there is nothing to sign in to.
    async function waitForSignInForm(maxMs = 45000) {
      const deadline = Date.now() + maxMs;
      while (Date.now() < deadline) {
        const fields = page.locator(
          'input[type="password"]:visible, input[type="email"]:visible, input[type="tel"]:visible, '
          + 'input[name*="phone" i]:visible, input[name*="user" i]:visible, '
          + 'input[name*="email" i]:visible, input[type="text"]:visible'
        );
        if (await fields.count() > 0) return true;
        await page.waitForTimeout(1000);
      }
      return false;
    }
    const formAppeared = await waitForSignInForm();
    if (!formAppeared) {
      report({ ok: false, reason: 'no sign-in form appeared, on this page or after a '
        + 'redirect, so there was nothing to sign in to' });
      return;
    }
    const code = process.env.QA_LOGIN_CODE || '';
    const passwordField = page.locator('input[type="password"]').first();
    const codeField = page.locator(
      'input[autocomplete="one-time-code"], input[name*="code" i], input[id*="code" i], input[name*="otp" i]'
    ).first();
    const hasPassword = await passwordField.count() > 0;
    const hasCode = await codeField.count() > 0;
    const identifierField = page.locator(
      'input[type="email"]:visible, input[type="tel"]:visible, input[name*="phone" i]:visible, '
      + 'input[name*="user" i]:visible, input[name*="email" i]:visible, input[type="text"]:visible'
    ).first();
    const hasIdentifier = await identifierField.count() > 0;
    if (!hasPassword && !hasCode && !hasIdentifier) {
      report({ ok: false, reason: 'the page shows no field to sign in with, so there was '
        + 'nothing on it to sign in to' });
      return;
    }
    // The submit control, not the first button in the form: country pickers and
    // visibility toggles are buttons too.
    async function pickSubmit(target) {
      const typed = target.locator('button[type="submit"]:visible').first();
      if (await typed.count()) return typed;
      const named = target.locator('button:visible', {
        hasText: /send|continue|sign in|log in|submit|verify|ابعتي|متابعة|دخول|تأكيد|تحقق/i,
      }).first();
      if (await named.count()) return named;
      return target.locator('button:visible').last();
    }

    const screenCode = process.env.QA_LOGIN_SCREEN_CODE === '1';
    if (hasCode && !hasPassword && !code && !screenCode) {
      report({ ok: false, needs_code: true,
        reason: 'this site signs in with a one-time code, so it needs the code as well' });
      return;
    }

    // Some demo builds print the code on the page. Read it from what is on screen.
    async function codeFromScreen(exclude) {
      const digits = (exclude || '').replace(/\D/g, '');
      for (let attempt = 0; attempt < 5; attempt += 1) {
        const text = (await page.locator('body').innerText().catch(() => '')) || '';
        const found = (text.match(/\b\d{4,8}\b/g) || [])
          .filter((value) => !digits.includes(value)
                          && !digits.includes(value.replace(/^0+/, '')));
        found.sort((a, b) => Math.abs(6 - a.length) - Math.abs(6 - b.length));
        if (found.length) return found[0];
        await page.waitForTimeout(1500);
      }
      return '';
    }

    async function typeCode(value) {
      // Wait for the code boxes to render: a hidden input with the same name often
      // exists before the visible ones do.
      // One box per digit: some widgets report a box that :visible does not accept,
      // so count the real inputs instead of trusting the pseudo-class.
      const boxes = page.locator(
        'input:not([type="hidden"]):not([type="radio"]):not([type="checkbox"])'
      );
      for (let attempt = 0; attempt < 6; attempt += 1) {
        const count = await boxes.count();
        if (count >= value.length && count > 1) {
          for (let index = 0; index < value.length; index += 1) {
            await boxes.nth(index).click({ timeout: 5000 }).catch(() => {});
            await boxes.nth(index).fill(value[index], { timeout: 5000 }).catch(async () => {
              await page.keyboard.type(value[index]);
            });
          }
          return true;
        }
        const field = page.locator(
          'input[name="code"]:visible, input[autocomplete="one-time-code"]:visible, '
          + 'input[name*="code" i]:visible, input[type="tel"]:visible'
        ).first();
        if (await field.count()) {
          await field.fill(value);
          return true;
        }
        await page.waitForTimeout(1200);
      }
      return false;
    }
    // The panel sends whatever the sign-in page actually asked for, keyed by the
    // name/id of each control. Fill those first, in the page's own terms.
    let supplied = {};
    try {
      supplied = JSON.parse(process.env.QA_LOGIN_FIELDS || '{}') || {};
    } catch (error) {
      supplied = {};
    }
    const isCodeKey = (key) => /code|otp/i.test(key);
    const fillByKey = async (key, value) => {
      const safe = String(key).replace(/"/g, '');
      const candidates = [
        `input[name="${safe}"]`, `input[id="${safe}"]`, `textarea[name="${safe}"]`,
        `select[name="${safe}"]`, `input[placeholder*="${safe}" i]`,
        `input[aria-label*="${safe}" i]`,
      ];
      for (const selector of candidates) {
        const field = page.locator(selector).first();
        if (await field.count()) {
          await field.fill(value).catch(async () => { await field.selectOption(value).catch(() => {}); });
          return true;
        }
      }
      return false;
    };
    let filledCount = 0;
    for (const [key, value] of Object.entries(supplied)) {
      if (!value || isCodeKey(key)) continue;
      if (await fillByKey(key, value)) filledCount += 1;
    }
    const userField = identifierField;
    if (!filledCount && await userField.count() > 0) await userField.fill(username);
    if (hasPassword) {
      if (!Object.keys(supplied).some((key) => /pass/i.test(key))) {
        await passwordField.fill(password);
      }
      await passwordField.press('Enter');
    } else {
      // A code flow: send the identifier first, then submit the code it shows.
      const sendButton = await pickSubmit(page);
      if (await sendButton.count() > 0) await sendButton.click();
      await page.waitForLoadState('networkidle', { timeout: 20000 }).catch(() => {});
      await page.waitForTimeout(3000);
      const suppliedCode = Object.entries(supplied)
        .find(([key]) => isCodeKey(key));
      const codeValue = code || (suppliedCode && suppliedCode[1])
        || (await codeFromScreen(username));
      if (!codeValue) {
        report({ ok: false, needs_code: true,
          reason: 'the site asked for a code and none could be read from the page' });
        return;
      }
      const typed = await typeCode(codeValue);
      if (!typed) {
        report({ ok: false, needs_code: true,
          reason: 'the code field did not appear after the phone number was entered' });
        return;
      }
      const submit = await pickSubmit(page);
      if (await submit.count()) await submit.click();
      else await page.keyboard.press('Enter');
    }
    // Come back from the identity provider before deciding anything: the app is the
    // thing that has to be loaded when this returns.
    const appHost = new URL(base).host;
    await page.waitForURL((target) => {
      try { return new URL(target).host === appHost; } catch (e) { return false; }
    }, { timeout: 45000 }).catch(() => {});
    await page.waitForLoadState('networkidle', { timeout: 20000 }).catch(() => {});
    await page.waitForTimeout(1500);

    const stillThere = await page.locator(
      'input[type="password"], input[autocomplete="one-time-code"], input[name*="code" i]'
    ).count();
    await fs.promises.mkdir(outDir, { recursive: true });
    const state = await context.storageState();
    await fs.promises.writeFile(path.join(outDir, 'state.json'), JSON.stringify(state));
    report({
      ok: stillThere === 0,
      reason: stillThere === 0
        ? 'signed in, session saved for the tests'
        : 'the login form was still there after submitting, so the sign-in did not take',
      url: page.url(),
    });
  } catch (error) {
    report({ ok: false, reason: `the sign-in could not run: ${error.message}` });
  } finally {
    await browser.close();
  }
})();
