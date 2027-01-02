import { chromium } from '/w/playwright/index.mjs';
import { mkdtempSync, writeFileSync } from 'node:fs';
const ext = '/w/extension';
const c = await chromium.launchPersistentContext(mkdtempSync('/run/w/p-'), { executablePath: '/w/chromium/chrome-linux64/chrome', headless: false, locale: 'en-US', chromiumSandbox: true, viewport: null,
  args: [`--disable-extensions-except=${ext}`, `--load-extension=${ext}`, '--password-store=basic', '--use-mock-keychain', '--disable-background-networking', '--no-proxy-server'] });
if (!c.serviceWorkers()[0]) await c.waitForEvent('serviceworker', { timeout: 20000 });
writeFileSync('/run/w/ready', '1'); await new Promise((r) => setTimeout(r, 40000)); await c.close();
