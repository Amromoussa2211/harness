// Target project for the QA Harness UI.
//
// The harness writes a spec per story into shared-state/<story>/execution/spec/
// and copies it into this directory for the run, so testDir is the root and
// testMatch only picks up *.spec.js.
//
// PW_CHANNEL=chrome uses an installed Google Chrome instead of the bundled
// Playwright browsers; the UI sets it when it finds one on the machine.

const { defineConfig, devices } = require('@playwright/test');

// QA_DEVICE comes from the UI: the same engine, a phone viewport and UA.
const PRESETS = {
  'iphone-13': devices['iPhone 13'],
  'pixel-5': devices['Pixel 5'],
  'android-360': { ...devices['Pixel 5'], viewport: { width: 360, height: 800 } },
};
const preset = PRESETS[process.env.QA_DEVICE] || {};

module.exports = defineConfig({
  testDir: '.',
  testMatch: /.*\.spec\.js/,
  testIgnore: ['node_modules/**', 'runs/**'],
  timeout: 45000,
  retries: 0,
  // A run of many pages can go in parallel: each test opens its own page and only
  // reads. Without fullyParallel, tests in one file run serially whatever workers say.
  fullyParallel: true,
  workers: Number(process.env.QA_WORKERS || 1),
  reporter: [['line']],
  use: {
    ...preset,
    baseURL: process.env.BASE_URL || 'http://localhost:8080',
    headless: true,
    storageState: process.env.QA_STORAGE_STATE || undefined,
    channel: process.env.PW_CHANNEL || undefined,
    ignoreHTTPSErrors: true,
    screenshot: 'only-on-failure',
    trace: 'off',
  },
});
