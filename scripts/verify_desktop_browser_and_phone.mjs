/**
 * Hosted Browser + Phone Web View verifier (Row 4 of the Desktop migration proof).
 *
 * Drives real Chromium and WebKit against a running Avibe instance (serving the
 * published release wheel's `ui/dist`, with no Desktop globals) at desktop
 * (1280x800) and phone (iPhone 13, 390x844) viewports. Verifies positive
 * hydration on `/` and `/settings/general`, zero take-over DOM nodes/dialogs,
 * zero lazy DesktopTakeoverHost/Dialog chunk fetches, and zero API/IPC requests
 * to desktop migration/takeover endpoints or Tauri IPC.
 *
 * Zero screenshots saved or uploaded. Emits strictly closed-field JSON.
 */
import fs from 'node:fs';
import { createRequire } from 'node:module';
import path from 'node:path';

const BASE_URL = process.env.AVIBE_BASE_URL || 'http://127.0.0.1:5123';
const REPO_ROOT = process.env.AVIBE_REPO_ROOT || path.resolve(process.cwd());
const OUTPUT_PATH = process.env.VERIFY_OUTPUT_PATH || path.join(process.env.RUNNER_TEMP || '/tmp', 'desktop-browser-phone.json');
const RELEASE_TAG = process.env.RELEASE_TAG || null;
const EXPECTED_VERSION = process.env.EXPECTED_PACKAGE_VERSION || null;

const require = createRequire(path.join(REPO_ROOT, 'ui/package.json'));
const { chromium, webkit, devices } = require('playwright');

function lookupDotted(obj, dotted) {
  let cur = obj;
  for (const seg of dotted.split('.')) {
    if (!cur || typeof cur !== 'object' || !(seg in cur)) return null;
    cur = cur[seg];
  }
  return typeof cur === 'string' && cur.trim() ? cur.trim() : null;
}

function loadI18nContract() {
  const en = JSON.parse(fs.readFileSync(path.join(REPO_ROOT, 'ui/src/i18n/en.json'), 'utf8'));
  const zh = JSON.parse(fs.readFileSync(path.join(REPO_ROOT, 'ui/src/i18n/zh.json'), 'utf8'));
  const forbiddenKeys = [
    'desktopTakeover.dialog.title',
    'desktopTakeover.dialog.accept',
    'desktopTakeover.dialog.decline',
    'desktopTakeover.dialog.bodyFirst',
    'desktopTakeover.settings.title',
    'desktopTakeover.settings.action',
    'desktopTakeover.settings.managedDescription',
  ];
  const forbidden = new Set();
  for (const catalog of [en, zh]) {
    for (const key of forbiddenKeys) {
      const val = lookupDotted(catalog, key);
      if (val) forbidden.add(val);
    }
  }
  return {
    forbiddenStrings: [...forbidden],
    languageTitle: lookupDotted(en, 'settings.general.languageTitle') || 'Language',
    appearanceTitle: lookupDotted(en, 'settings.general.appearanceTitle') || 'Appearance',
    autosavedText: lookupDotted(en, 'settings.general.autosaved') || 'Changes are saved automatically',
    desktopMiniTitle: lookupDotted(en, 'settings.general.desktopMini.title') || 'Desktop Mini',
    remoteInstallTitle: lookupDotted(en, 'settings.general.remoteInstallTitle') || 'Allow remote installs',
  };
}

const FORBIDDEN_REQUEST_RE = /desktop_migration|desktop-migration|takeover|ipc\.localhost|__tauri/i;
const TAURI_IPC_RE = /ipc\.localhost|__tauri|tauri:/i;
const FORBIDDEN_LAZY_HOST_ASSET_RE = /DesktopTakeoverHost|DesktopTakeoverDialog/i;

async function runCase(browserType, browserName, profileName, contextOptions, contract) {
  const browser = await browserType.launch();
  const context = await browser.newContext(contextOptions);
  const page = await context.newPage();

  let phase = 'home';
  const requests = [];
  const forbiddenRequests = [];
  const forbiddenLazyHostAssets = [];
  const staticTakeoverAssets = [];
  const pageErrors = [];

  page.on('request', (req) => {
    const rawUrl = req.url();
    let safePath = rawUrl;
    let pathname = '';
    try {
      const parsed = new URL(rawUrl);
      pathname = parsed.pathname;
      safePath = `${parsed.origin}${parsed.pathname}`;
    } catch {
      // Keep raw scheme/host for non-HTTP URLs if any.
    }
    requests.push({ method: req.method(), path: safePath, type: req.resourceType(), phase });
    const isStaticAsset = pathname.startsWith('/assets/') && /\.(js|css|mjs)$/i.test(pathname) && !TAURI_IPC_RE.test(rawUrl);
    if (isStaticAsset) {
      if (FORBIDDEN_LAZY_HOST_ASSET_RE.test(pathname)) {
        forbiddenLazyHostAssets.push({ phase, path: pathname });
      }
      if (FORBIDDEN_REQUEST_RE.test(pathname)) {
        staticTakeoverAssets.push({ phase, path: pathname });
      }
    } else if (FORBIDDEN_REQUEST_RE.test(rawUrl) || TAURI_IPC_RE.test(rawUrl)) {
      forbiddenRequests.push({ phase, method: req.method(), path: safePath });
    }
  });
  page.on('pageerror', (err) => {
    pageErrors.push(String(err?.name || 'Error'));
  });

  try {
    // 1) Home `/`
    await page.goto(`${BASE_URL}/`, { waitUntil: 'domcontentloaded', timeout: 30000 });
    await page.waitForFunction(
      () => (document.getElementById('root')?.innerText || '').trim().length > 0,
      { timeout: 20000 },
    );
    await page.waitForTimeout(2500);

    const homeCheck = await page.evaluate((needles) => {
      const text = document.body?.innerText || '';
      const dialogs = [...document.querySelectorAll('[role="dialog"]')].map((el) => el.textContent || '');
      const hits = needles.filter((s) => text.includes(s));
      const dialogHits = dialogs.filter((d) => needles.some((s) => d.includes(s)));
      return {
        hasDesktopShellGlobal: typeof window.__AVIBE_DESKTOP_SHELL__ !== 'undefined',
        hasTauriInternals: typeof window.__TAURI_INTERNALS__ !== 'undefined',
        bodyTextLength: text.trim().length,
        dialogCount: dialogs.length,
        takeoverTextHitsCount: hits.length,
        takeoverDialogCount: dialogHits.length,
      };
    }, contract.forbiddenStrings);

    // 2) Settings > General `/settings/general`
    phase = 'settings_general';
    await page.goto(`${BASE_URL}/settings/general`, { waitUntil: 'domcontentloaded', timeout: 30000 });
    await page.waitForFunction(
      ({ languageTitle, appearanceTitle, autosavedText }) => {
        const text = document.body?.innerText || '';
        return text.includes(languageTitle) && text.includes(appearanceTitle) && text.includes(autosavedText);
      },
      {
        languageTitle: contract.languageTitle,
        appearanceTitle: contract.appearanceTitle,
        autosavedText: contract.autosavedText,
      },
      { timeout: 20000 },
    );
    await page.waitForTimeout(2500);

    const settingsCheck = await page.evaluate(({ needles, languageTitle, appearanceTitle, autosavedText, desktopMiniTitle, remoteInstallTitle }) => {
      const text = document.body?.innerText || '';
      const dialogs = [...document.querySelectorAll('[role="dialog"]')].map((el) => el.textContent || '');
      const hits = needles.filter((s) => text.includes(s));
      const dialogHits = dialogs.filter((d) => needles.some((s) => d.includes(s)));
      return {
        urlPath: window.location.pathname,
        hasLanguage: text.includes(languageTitle),
        hasAppearance: text.includes(appearanceTitle),
        hasAutosaved: text.includes(autosavedText),
        hasDesktopMini: text.includes(desktopMiniTitle),
        hasRemoteInstalls: text.includes(remoteInstallTitle),
        dialogCount: dialogs.length,
        takeoverTextHitsCount: hits.length,
        takeoverDialogCount: dialogHits.length,
      };
    }, {
      needles: contract.forbiddenStrings,
      languageTitle: contract.languageTitle,
      appearanceTitle: contract.appearanceTitle,
      autosavedText: contract.autosavedText,
      desktopMiniTitle: contract.desktopMiniTitle,
      remoteInstallTitle: contract.remoteInstallTitle,
    });

    const apiPaths = [...new Set(requests.filter((r) => r.path.includes('/api/')).map((r) => `${r.method} ${new URL(r.path).pathname}`))].sort();
    const failures = [];
    if (homeCheck.hasDesktopShellGlobal || homeCheck.hasTauriInternals) failures.push('unexpected_desktop_globals');
    if (homeCheck.bodyTextLength === 0) failures.push('home_empty_body');
    if (homeCheck.takeoverTextHitsCount > 0 || homeCheck.takeoverDialogCount > 0) failures.push('home_takeover_dom_present');
    if (!settingsCheck.hasLanguage || !settingsCheck.hasAppearance || !settingsCheck.hasAutosaved) {
      failures.push('settings_general_not_hydrated');
    }
    if (settingsCheck.takeoverTextHitsCount > 0 || settingsCheck.takeoverDialogCount > 0) {
      failures.push('settings_takeover_dom_present');
    }
    if (forbiddenRequests.length > 0) failures.push('forbidden_desktop_migration_request');
    if (forbiddenLazyHostAssets.length > 0) failures.push('forbidden_lazy_takeover_host_loaded');

    return {
      case: `${browserName}_${profileName}`,
      browser: browserName,
      profile: profileName,
      status: failures.length === 0 ? 'pass' : 'fail',
      failures,
      home: homeCheck,
      settings_general: settingsCheck,
      total_requests: requests.length,
      api_endpoints_called: apiPaths,
      forbidden_requests: forbiddenRequests,
      forbidden_lazy_host_assets: forbiddenLazyHostAssets,
      static_takeover_assets_observed: [...new Set(staticTakeoverAssets.map((a) => `${a.phase}:${a.path}`))].sort(),
      page_error_count: pageErrors.length,
    };
  } finally {
    await context.close();
    await browser.close();
  }
}

async function main() {
  const contract = loadI18nContract();
  if (contract.forbiddenStrings.length < 10) {
    throw new Error(`Expected >= 10 forbidden en+zh takeover strings from ui/src/i18n, got ${contract.forbiddenStrings.length}`);
  }
  const iphone = devices['iPhone 13'];
  const phoneOpts = {
    viewport: iphone.viewport,
    userAgent: iphone.userAgent,
    deviceScaleFactor: iphone.deviceScaleFactor,
    isMobile: true,
    hasTouch: true,
    locale: 'en-US',
  };
  const desktopOpts = {
    viewport: { width: 1280, height: 800 },
    isMobile: false,
    hasTouch: false,
    locale: 'en-US',
  };

  const results = [
    await runCase(chromium, 'chromium', 'desktop_browser', desktopOpts, contract),
    await runCase(chromium, 'chromium', 'phone_web', phoneOpts, contract),
    await runCase(webkit, 'webkit', 'desktop_browser', desktopOpts, contract),
    await runCase(webkit, 'webkit', 'phone_web', phoneOpts, contract),
  ];

  const allPass = results.every((r) => r.status === 'pass');
  const evidence = {
    condition: 'row4_browser_and_phone_web_view',
    release_tag: RELEASE_TAG,
    expected_package_version: EXPECTED_VERSION,
    status: allPass ? 'pass' : 'fail',
    forbidden_string_count_checked: contract.forbiddenStrings.length,
    scope_boundary: 'Covers Chromium and WebKit desktop (1280x800) and iPhone 13 (390x844) web view against the published release wheel on loopback HTTP; native iOS app and remote avibe.bot tunnel require separate manual/device check.',
    results,
  };
  fs.writeFileSync(OUTPUT_PATH, `${JSON.stringify(evidence, null, 2)}\n`, 'utf8');
  console.log(JSON.stringify(evidence, null, 2));
  if (!allPass) {
    process.exit(1);
  }
}

await main();
