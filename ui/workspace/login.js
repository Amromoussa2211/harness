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
    await page.goto(base, { waitUntil: 'domcontentloaded', timeout: 30000 });
    const passwordField = page.locator('input[type="password"]').first();
    if (await passwordField.count() === 0) {
      report({ ok: false, reason: 'no password field on the page, so there was nothing to sign in to' });
      return;
    }
    const userField = page.locator(
      'input[type="email"], input[name*="user" i], input[name*="email" i], input[id*="user" i], input[type="text"]'
    ).first();
    if (await userField.count() > 0) await userField.fill(username);
    await passwordField.fill(password);
    await passwordField.press('Enter');
    await page.waitForLoadState('networkidle', { timeout: 20000 }).catch(() => {});
    await page.waitForTimeout(1000);

    const stillThere = await page.locator('input[type="password"]').count();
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
