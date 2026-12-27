import { defineConfig, devices } from '@playwright/test';

export default defineConfig({
  testDir: './e2e/main-flow-smoke',
  testMatch: /mark-unread-smoke\.spec\.ts/,
  timeout: 480_000,
  expect: { timeout: 15_000 },
  fullyParallel: false,
  workers: 1,
  retries: 0,
  reporter: 'list',
  outputDir: 'e2e/.artifacts/mark-unread-smoke',
  use: {
    ignoreHTTPSErrors: true,
    trace: 'off',
    video: 'off',
    screenshot: 'off',
  },
  projects: [
    { name: 'chromium', use: { ...devices['Desktop Chrome'] } },
    { name: 'webkit', use: { ...devices['Desktop Safari'] } },
  ],
});
