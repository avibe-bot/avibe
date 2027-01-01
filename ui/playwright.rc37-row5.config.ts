import { defineConfig, devices } from '@playwright/test';

export default defineConfig({
  testDir: './e2e/main-flow-smoke',
  testMatch: ['**/rc309-*.spec.ts', '**/rc3010-*.spec.ts', '**/rc3011-*.spec.ts', '**/v330-*.spec.ts'],
  timeout: 600_000,
  expect: { timeout: 20_000 },
  fullyParallel: false,
  workers: 1,
  retries: 0,
  reporter: 'list',
  outputDir: 'e2e/.artifacts/rc3011-pw',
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
