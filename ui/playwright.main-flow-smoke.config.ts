import { defineConfig, devices } from '@playwright/test';

// Real hosted-mode browser main-flow smoke against isolated loopback Avibe
// instances (real built ui/dist, vibe/ui_server.py, main.py Controller, SQLite,
// /api/events WebSocket/SSE, loopback TLS proxy, loopback OIDC IdP, and a
// deterministic fake-claude CLI at the external model boundary).
//
// Each spec spawns and tears down its own isolated harness process via
// tests/e2e/drivers/browser_main_flow_harness.py.
// Only worker processes inherit this private directory from global setup.
const probeDir = process.env.AVIBE_SMOKE_NETWORK_PROBE;

export default defineConfig({
  globalSetup: './e2e/main-flow-smoke/networkProbe.ts',
  testDir: './e2e/main-flow-smoke',
  outputDir: process.env.AVIBE_TEST_ARTIFACT_DIR ?? './e2e/.artifacts/main-flow-smoke',
  timeout: 120_000,
  workers: 1,
  retries: 0,
  use: {
    ignoreHTTPSErrors: true,
    locale: 'en-US',
    // Never capture raw Playwright traces containing cookies, CSRF tokens, or
    // auth request headers; structured sanitized JSON evidence is written explicitly.
    trace: 'off',
  },
  projects: [
    {
      name: 'chromium',
      testMatch: ['main-flow.spec.ts', 'cross-instance.spec.ts', 'new-device.spec.ts', 'new-device-passkey.spec.ts'],
      use: {
        ...devices['Desktop Chrome'],
        ...(probeDir && { launchOptions: { args: [`--log-net-log=${probeDir}/net-${process.pid}.json`] } }),
      },
    },
    {
      name: 'webkit',
      testMatch: ['main-flow.spec.ts'],
      use: { ...devices['Desktop Safari'] },
    },
  ],
});
