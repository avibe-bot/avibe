import { defineConfig, devices } from '@playwright/test';

export default defineConfig({
  testDir: './e2e/main-flow-smoke',
  testMatch: ['**/rc49-*.spec.ts', '**/rc48-*.spec.ts', '**/rc43-*.spec.ts', '**/rc42-*.spec.ts', '**/rc41-*.spec.ts', '**/rc40-*.spec.ts'],
  timeout: 240_000,
  expect: { timeout: 15_000 },
  fullyParallel: false,
  workers: 1,
  retries: 0,
  reporter: 'list',
  outputDir: 'e2e/.artifacts/rc37-row5-pw',
  use: {
    ignoreHTTPSErrors: true,
    actionTimeout: 15_000,
    navigationTimeout: 25_000,
    trace: 'off',
    video: 'off',
    screenshot: 'off',
  },
  projects: [
    { name: 'chromium', use: { ...devices['Desktop Chrome'] } },
    { name: 'webkit', use: { ...devices['Desktop Safari'] } },
  ],
});
