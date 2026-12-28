import { defineConfig, devices } from '@playwright/test';

export default defineConfig({
  testDir: './e2e/main-flow-smoke',
  outputDir: process.env.AVIBE_TEST_ARTIFACT_DIR ?? './e2e/.artifacts/rc32-pages',
  timeout: 240000,
  workers: 1,
  retries: 0,
  use: {
    ignoreHTTPSErrors: true,
    actionTimeout: 15_000,
    navigationTimeout: 25_000,
    locale: 'en-US',
    trace: 'off',
  },
  projects: [
    {
      name: 'chromium',
      testMatch: ['rc32-pages.spec.ts'],
      use: { ...devices['Desktop Chrome'] },
    },
    {
      name: 'webkit',
      testMatch: ['rc32-pages.spec.ts'],
      use: { ...devices['Desktop Safari'] },
    },
  ],
});
