import { defineConfig, devices } from '@playwright/test';

export default defineConfig({
  testDir: './e2e/main-flow-smoke',
  testMatch: ['**/rc12-vault-a6.spec.ts'],
  timeout: 600_000,
  expect: { timeout: 25_000 },
  fullyParallel: false,
  workers: 1,
  retries: 0,
  reporter: 'list',
  outputDir: 'e2e/.artifacts/vault-a6-pw',
  use: {
    ignoreHTTPSErrors: true,
    actionTimeout: 20_000,
    navigationTimeout: 30_000,
    trace: 'off',
    video: 'off',
    screenshot: 'off',
  },
  projects: [
    {
      name: 'chromium',
      use: {
        ...devices['Desktop Chrome'],
        launchOptions: { args: ['--disable-popup-blocking'] },
      },
    },
  ],
});
