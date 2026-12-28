// Target project for the QA Harness UI.
//
// The harness writes a spec per story into shared-state/<story>/execution/spec/
// and copies it into this directory for the run, so testDir is the root and
// testMatch only picks up *.spec.js.
//
// PW_CHANNEL=chrome uses an installed Google Chrome instead of the bundled
// Playwright browsers; the UI sets it when it finds one on the machine.

const { defineConfig } = require('@playwright/test');

module.exports = defineConfig({
  testDir: '.',
  testMatch: /.*\.spec\.js/,
  testIgnore: ['node_modules/**', 'runs/**'],
  timeout: 45000,
  retries: 0,
  workers: 1,
  reporter: [['line']],
  use: {
    baseURL: process.env.BASE_URL || 'http://localhost:8080',
    headless: true,
    channel: process.env.PW_CHANNEL || undefined,
    ignoreHTTPSErrors: true,
    screenshot: 'only-on-failure',
    trace: 'off',
  },
});
