import { spawn, type ChildProcess } from 'node:child_process';
import fs from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';

import { expect, test, type Browser, type BrowserContext, type Page } from '@playwright/test';
import { stubVoiceWorklet } from '../support/browserTest';

type FtmReady = {
  base_url: string;
  control_url: string;
  standin_url: string;
  standin_key: string;
  model_id: string;
  version: string;
  avibe_home: string;
};

type ErrorLog = {
  consoleErrors: Array<{ tag: string; ts: number; text: string }>;
  pageErrors: Array<{ tag: string; ts: number; text: string }>;
  http5xx: Array<{ tag: string; ts: number; status: number; method: string; url: string }>;
  http4xx: Array<{ tag: string; ts: number; status: number; method: string; url: string; code?: string }>;
};

const DESKTOP = { width: 1280, height: 800 };
const PHONE = { width: 390, height: 844 };

function isDocumentedExpected4xx(status: number, url: string): string | null {
  if (status === 403 && /\/api\/devices\/requests\/pending$/.test(url)) return 'unpaired_devices_pending_403';
  if (status === 404 && /\/api\/show-pages\/[^/]+\/access$/.test(url)) return 'no_show_page_access_probe_404';
  if (status === 404 && /\/api\/sessions\/[^/]+\/browser-handovers$/.test(url)) return 'no_browser_handover_404';
  if (status === 409 && /\/api\/models\/turns\/[^/]+\/provenance$/.test(url)) return 'unrouted_turn_provenance_409';
  return null;
}

function isDocumentedConsoleNoise(msg: string): boolean {
  if (/Viewport argument key "interactive-widget"/.test(msg)) return true;
  if (/\/api\/devices\/requests\/pending.*403/.test(msg)) return true;
  if (/device_access_forbidden/.test(msg)) return true;
  if (/Failed to load resource: the server responded with a status of (403|404)/.test(msg)) return true;
  return false;
}

function auditErrors(log: ErrorLog) {
  const expected4xxCounts: Record<string, number> = {};
  const unexpected4xx: ErrorLog['http4xx'] = [];
  let hasDraftConflict = false;
  for (const e of log.http4xx) {
    if (e.status === 409 && e.method === 'PUT' && /\/api\/sessions\/[^/]+\/draft$/.test(e.url) && e.code === 'draft_conflict') {
      expected4xxCounts['benign_draft_conflict_409'] = (expected4xxCounts['benign_draft_conflict_409'] || 0) + 1;
      hasDraftConflict = true;
      continue;
    }
    const reason = isDocumentedExpected4xx(e.status, e.url);
    if (reason) {
      expected4xxCounts[reason] = (expected4xxCounts[reason] || 0) + 1;
      if (e.status === 409) hasDraftConflict = true;
    } else unexpected4xx.push(e);
  }
  const unexpectedConsole: string[] = [];
  for (const c of log.consoleErrors) {
    if (isDocumentedConsoleNoise(c.text)) continue;
    if (hasDraftConflict && /status of 409 \(Conflict\)/.test(c.text)) continue;
    unexpectedConsole.push(c.text);
  }
  return {
    unexpected5xx: log.http5xx,
    unexpected4xx,
    expected4xxCounts,
    unexpectedConsole,
    pageErrors: log.pageErrors.map((p) => p.text),
  };
}

function attachTrackers(page: Page, tag: string, log: ErrorLog): void {
  page.on('console', (msg) => {
    if (msg.type() === 'error') {
      log.consoleErrors.push({ tag, ts: Date.now(), text: `${tag}: ${msg.text()}` });
    }
  });
  page.on('pageerror', (err) => {
    log.pageErrors.push({ tag, ts: Date.now(), text: `${tag}: ${err.message}` });
  });
  page.on('response', async (resp) => {
    const status = resp.status();
    const url = resp.url();
    const method = resp.request().method();
    if (status >= 500) {
      log.http5xx.push({ tag, ts: Date.now(), status, method, url });
    } else if (status >= 400) {
      let code: string | undefined;
      if (status === 409 && method === 'PUT' && /\/api\/sessions\/[^/]+\/draft$/.test(url)) {
        try {
          const j = (await resp.json()) as { error?: string; code?: string };
          code = j.code || j.error;
        } catch {
          code = undefined;
        }
      }
      log.http4xx.push({ tag, ts: Date.now(), status, method, url, code });
    }
  });
}

async function ctrlPost<T = Record<string, unknown>>(
  controlUrl: string,
  route: string,
  body: Record<string, unknown> = {},
): Promise<T> {
  const res = await fetch(`${controlUrl}${route}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  const json = (await res.json()) as T;
  if (!res.ok) throw new Error(`${route} failed (${res.status}): ${JSON.stringify(json)}`);
  return json;
}

async function ctrlGet<T = Record<string, unknown>>(controlUrl: string, route: string): Promise<T> {
  const res = await fetch(`${controlUrl}${route}`);
  const json = (await res.json()) as T;
  if (!res.ok) throw new Error(`${route} failed (${res.status}): ${JSON.stringify(json)}`);
  return json;
}

async function startFreshHome(opts: { poisonReply?: boolean; holdEngine?: boolean; useInstallShHome?: boolean } = {}): Promise<{ ready: FtmReady; stop: () => Promise<void> }> {
  const tmpDir = await fs.mkdtemp(path.join(tmpdir(), 'ftm-ready-'));
  const readyFile = path.join(tmpDir, 'ready.json');
  const repoRoot = path.resolve(process.cwd(), '..');
  const driver = path.join(repoRoot, 'tests', 'e2e', 'drivers', 'first_ten_min_harness.py');
  const vibePython = process.env.AVIBE_RC9_PYTHON || '';
  if (!vibePython) throw new Error('AVIBE_RC9_PYTHON is required');

  const stderrBuf: string[] = [];
  const args = [driver, '--ready-file', readyFile, '--vibe-python', vibePython];
  if (opts.useInstallShHome && process.env.AVIBE_INSTALL_SH_BIN && process.env.AVIBE_INSTALL_SH_HOME) {
    args.push('--vibe-bin', process.env.AVIBE_INSTALL_SH_BIN, '--existing-avibe-home', process.env.AVIBE_INSTALL_SH_HOME);
    if (process.env.AVIBE_INSTALL_SH_USER_HOME) args.push('--home-dir', process.env.AVIBE_INSTALL_SH_USER_HOME);
  }
  if (opts.poisonReply) args.push('--poison-reply');
  if (opts.holdEngine) {
    args.push('--hold-engine');
    if (process.env.FTM_ENGINE_CACHE_DIR) args.push('--engine-cache-dir', process.env.FTM_ENGINE_CACHE_DIR);
  }
  const child: ChildProcess = spawn(vibePython, args, { cwd: repoRoot, stdio: ['ignore', 'pipe', 'pipe'] });
  child.stderr?.on('data', (c: Buffer) => stderrBuf.push(c.toString('utf8')));
  child.stdout?.on('data', (c: Buffer) => stderrBuf.push(c.toString('utf8')));

  const stop = async () => {
    if (child.exitCode === null) {
      child.kill('SIGTERM');
      await new Promise((r) => setTimeout(r, 2000));
      if (child.exitCode === null) child.kill('SIGKILL');
    }
    await fs.rm(tmpDir, { recursive: true, force: true }).catch(() => {});
  };

  const deadline = Date.now() + 120_000;
  while (Date.now() < deadline) {
    if (child.exitCode !== null) {
      throw new Error(`first_ten_min_harness exited (${child.exitCode}): ${stderrBuf.join('').slice(-2000)}`);
    }
    try {
      const raw = await fs.readFile(readyFile, 'utf-8');
      if (raw.trim()) return { ready: JSON.parse(raw) as FtmReady, stop };
    } catch {
      // keep waiting
    }
    await new Promise((r) => setTimeout(r, 300));
  }
  await stop();
  throw new Error(`first_ten_min_harness did not become ready within 120s: ${stderrBuf.join('').slice(-2000)}`);
}

async function makeCleanContext(browser: Browser, device: 'desktop' | 'phone', lang: 'zh' | 'en'): Promise<BrowserContext> {
  // ZERO storage seeded; only stubVoiceWorklet per UI lead 60173 #2 (Linux WebKit voice worklet freeze).
  const locale = lang === 'zh' ? 'zh-CN' : 'en-US';
  const ctx = await browser.newContext(
    device === 'desktop'
      ? { viewport: DESKTOP, locale }
      : { viewport: PHONE, hasTouch: true, isMobile: true, locale },
  );
  await stubVoiceWorklet(ctx);
  return ctx;
}

/** UI lead rule #2: capture BOTH a screenshot AND the full visible text + button list of EVERY screen before leaving it! */
async function captureScreen(page: Page, outDir: string, slug: string): Promise<{ text: string; url: string; buttons: string[] }> {
  await page.waitForTimeout(400);
  await fs.mkdir(outDir, { recursive: true });
  const pngPath = path.join(outDir, `${slug}.png`);
  try {
    await page.screenshot({ path: pngPath, fullPage: false, animations: 'disabled', timeout: 30_000 });
  } catch {
    await page.screenshot({ path: pngPath, fullPage: false, timeout: 30_000 }).catch(() => {});
  }
  const snap = await page.evaluate(() => {
    const text = (document.body?.innerText || '').trim();
    const btns = Array.from(document.querySelectorAll('button, [role="button"], a[href]'))
      .filter((el) => {
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
      })
      .map((el) => {
        const label = (el.textContent || el.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim();
        const dis = (el as HTMLButtonElement).disabled ? ' [DISABLED]' : '';
        return `${label || '(icon)'}${dis}`;
      });
    return { text, buttons: btns, url: window.location.href };
  });
  const txtBody = [
    `=== SCREEN: ${slug} ===`,
    `TIMESTAMP: ${new Date().toISOString()}`,
    `URL: ${snap.url}`,
    `VISIBLE BUTTONS (${snap.buttons.length}):`,
    ...snap.buttons.map((b) => `  - ${b}`),
    '',
    '=== FULL VISIBLE TEXT ===',
    snap.text,
    '',
  ].join('\n');
  await fs.writeFile(path.join(outDir, `${slug}.txt`), txtBody, 'utf-8');
  return snap;
}

async function selectLanguageByClicks(page: Page, lang: 'zh' | 'en'): Promise<void> {
  // Click the round LanguageSwitcher trigger in SetupHeader, then click the target language option!
  const langBtn = page.locator('header button[aria-label*="语言"], header button[aria-label*="Language"], header button[aria-haspopup]').first();
  await expect(langBtn, 'Setup header must show LanguageSwitcher button').toBeVisible({ timeout: 15_000 });
  await langBtn.click();
  const optRe = lang === 'zh' ? /简体中文|中文/ : /English/;
  const opt = page.locator('[data-radix-popper-content-wrapper] button, [role="menuitem"], [role="menuitemradio"], [role="option"], button')
    .filter({ hasText: optRe })
    .first();
  await expect(opt, `Language menu must offer ${lang}`).toBeVisible({ timeout: 8_000 });
  await opt.click();
  if (lang === 'zh') {
    await expect(page.getByRole('button', { name: /立即开始/ }).first()).toBeVisible({ timeout: 10_000 });
  } else {
    await expect(page.getByRole('button', { name: /Get started/i }).first()).toBeVisible({ timeout: 10_000 });
  }
}

async function fillCustomApiKeyInDialog(
  page: Page,
  standinUrl: string,
  standinKey: string,
  outDir: string,
  prefix: string,
  dialogsBefore = 0,
  holdReleaseHook?: () => Promise<Record<string, unknown>>,
): Promise<{ closedWhileEngineHeld?: boolean; heldWaitStatusText?: string; releaseReceipt?: Record<string, unknown> }> {
  const dlg = page.locator('[role="dialog"]').last();
  await expect(dlg, 'Add provider dialog must be visible').toBeVisible({ timeout: 12_000 });
  await captureScreen(page, outDir, `${prefix}-dialog-open`);

  // Switch to API Key method tab if present (in AddSourceDialog; Settings AddApiKeyDialog opens directly on API Key form)
  const apiKeyTab = dlg.getByRole('tab', { name: /API Key/i }).or(dlg.locator('button').filter({ hasText: /^API Key$/i })).first();
  if ((await apiKeyTab.count()) > 0 && (await apiKeyTab.isVisible())) {
    await apiKeyTab.click();
    await page.waitForTimeout(300);
    await captureScreen(page, outDir, `${prefix}-dialog-apikey-tab`);
  }

  // Fill Base URL (autoComplete="url") and API Key (password input)
  const urlInput = dlg.locator('input[autocomplete="url"], input[placeholder*="http"]').first();
  await expect(urlInput, 'Custom API Key form must show Base URL input').toBeVisible({ timeout: 10_000 });
  await urlInput.fill(standinUrl);

  const keyInput = dlg.locator('input[type="password"], input[autocomplete="off"]').last();
  await expect(keyInput, 'Custom API Key form must show API Key input').toBeVisible({ timeout: 10_000 });
  await keyInput.fill(standinKey);

  // Exercise Show/Hide key toggle button (UI lead rule #4: press every drawn button!)
  const revealBtn = dlg.locator('button[aria-label*="显示"], button[aria-label*="Show"], button[aria-label*="隐藏"], button[aria-label*="Hide"]').first();
  if ((await revealBtn.count()) > 0 && (await revealBtn.isVisible())) {
    await revealBtn.click();
    await expect(keyInput).toHaveAttribute('type', 'text');
    await revealBtn.click();
    await expect(keyInput).toHaveAttribute('type', 'password');
  }

  // Wait briefly for protocol auto-detection (`Anthropic`) to settle (debounce 700ms + probe)
  await expect
    .poll(async () => {
      const note = await dlg.locator('[data-detection]').first().getAttribute('data-detection').catch(() => null);
      return note === 'detected' || note === 'unrecognised';
    }, { timeout: 15_000, intervals: [200] })
    .toBe(true)
    .catch(() => {});

  // If format selector opened or is available, confirm Anthropic is selected
  const anthBtn = dlg.locator('button').filter({ hasText: /Anthropic/i }).first();
  if ((await anthBtn.count()) > 0 && (await anthBtn.isVisible())) {
    const pressed = await anthBtn.getAttribute('aria-pressed');
    if (pressed !== 'true') await anthBtn.click();
  }

  await captureScreen(page, outDir, `${prefix}-dialog-filled`);

  // Click Add / Save button in dialog footer
  const submitBtn = dlg.locator('button[type="submit"], button').filter({ hasText: /^(添加|添加供应商|保存|Add|Add provider|Save)$/i }).last();
  await expect(submitBtn, 'Add dialog submit button must be visible & enabled').toBeEnabled({ timeout: 12_000 });
  await submitBtn.click();

  let closedWhileEngineHeld: boolean | undefined;
  let heldWaitStatusText: string | undefined;
  let releaseReceipt: Record<string, unknown> | undefined;
  if (holdReleaseHook) {
    // Engine lead /53796 & release lead /53798 true #7239 / 新11 proof (WITHOUT VIBE_MODEL_HUB_ENGINE_MANIFEST_PATH!):
    // While the real engine download crawls at 20 KB/s via HTTPS_PROXY, the Add API Key form MUST close BY ITSELF
    // (~0.4s) and show the saved key BEFORE we unthrottle the download!
    await expect(
      urlInput,
      '#7239 / 新11: Add API Key dialog MUST close by itself while real engine download is still crawling at 20 KB/s',
    ).toHaveCount(0, { timeout: 20_000 });
    closedWhileEngineHeld = true;
    const heldSnap = await captureScreen(page, outDir, `${prefix}-saved-while-engine-still-downloading`);
    heldWaitStatusText = heldSnap.text.slice(0, 800);
    // Now unthrottle the live TCP download (RATE=0) so the real engine finishes at full speed!
    releaseReceipt = await holdReleaseHook();
  }

  // Wait for the Add API Key form itself (urlInput) to disappear — in Setup the dialog closes completely,
  // while in Settings -> Models it closes and immediately opens the new Provider Detail dialog!
  await expect(urlInput, 'Add API Key form must close after saving valid standin key').toHaveCount(0, { timeout: 90_000 });
  await page.waitForTimeout(400);
  if ((await page.locator('[role="dialog"]').count()) > dialogsBefore) {
    await captureScreen(page, outDir, `${prefix}-post-save-detail-dialog`);
    const topDlg = page.locator('[role="dialog"]').last();
    const closeDetailBtn = topDlg.locator('button[aria-label*="关闭"], button[aria-label*="Close"]').last();
    if ((await closeDetailBtn.count()) > 0 && (await closeDetailBtn.isVisible())) {
      await closeDetailBtn.click();
    } else {
      await page.keyboard.press('Escape');
    }
    await expect(page.locator('[role="dialog"]'), 'Post-save Provider Detail dialog must close cleanly').toHaveCount(dialogsBefore, { timeout: 10_000 });
  }
  return { closedWhileEngineHeld, heldWaitStatusText, releaseReceipt };
}

async function sendComposerMessage(page: Page, text: string): Promise<void> {
  const editor = page.locator('textarea, [contenteditable="true"]').first();
  await expect(editor, 'Composer must be visible').toBeVisible({ timeout: 20_000 });
  await editor.click();
  await page.keyboard.type(text);
  const sendBtn = page.locator('button[type="submit"], button[aria-label*="发送"], button[aria-label*="Send"]').last();
  if ((await sendBtn.count()) > 0 && (await sendBtn.isVisible()) && (await sendBtn.isEnabled())) {
    await sendBtn.click();
  } else {
    await page.keyboard.press('Enter');
  }
}

async function waitForStandinReply(page: Page, tag: string, timeoutMs = 90_000): Promise<number> {
  const re = new RegExp(`FTM_(?:PARTNER_)?REPLY::[^\\n]*${tag}`);
  const t0 = Date.now();
  await expect
    .poll(
      async () => page.locator('main [data-message-id]').filter({ hasText: re }).count(),
      { timeout: timeoutMs, intervals: [250], message: `Waiting for 1 standin reply bubble carrying FTM_...REPLY::...${tag}` },
    )
    .toBe(1);
  return Date.now() - t0;
}

async function countExchanges(page: Page, tag: string): Promise<{ userCount: number; replyCount: number }> {
  const reReply = new RegExp(`FTM_(?:PARTNER_)?REPLY::[^\\n]*${tag}`);
  await expect
    .poll(
      async () => {
        const u = await page.locator('main [data-message-id]').filter({ hasText: tag }).filter({ hasNotText: /FTM_(?:PARTNER_)?REPLY::/ }).count();
        const r = await page.locator('main [data-message-id]').filter({ hasText: reReply }).count();
        return u >= 1 && r >= 1;
      },
      { timeout: 10_000, intervals: [200] },
    )
    .toBe(true)
    .catch(() => {});
  const replyCount = await page.locator('main [data-message-id]').filter({ hasText: reReply }).count();
  const userCount = await page.locator('main [data-message-id]').filter({ hasText: tag }).filter({ hasNotText: /FTM_(?:PARTNER_)?REPLY::/ }).count();
  return { userCount, replyCount };
}

// ============================================================================
// TEST 1: Full First-Ten-Minutes Walk (Path 1: With Provider + Path 2: Set up later)
// ============================================================================
test('FTM Full: fresh 3.3.0rc9 install -> clicks-only setup (with provider + Set up later) -> real engine -> first answers', async ({ browser }, testInfo) => {
  test.setTimeout(900_000);
  const engine = testInfo.project.name;
  const device = (process.env.FTM_DEVICE === 'phone' ? 'phone' : 'desktop') as 'desktop' | 'phone';
  const lang = (process.env.FTM_LANG === 'en' ? 'en' : 'zh') as 'zh' | 'en';
  const label = process.env.FTM_LABEL || `${engine}-${device}-${lang}`;
  const outRoot = path.resolve(process.cwd(), 'e2e/.artifacts/ftm-reports', label);
  const outWithProvider = path.join(outRoot, 'path1-with-provider');
  const outSetUpLater = path.join(outRoot, 'path2-set-up-later');
  await fs.mkdir(outWithProvider, { recursive: true });
  await fs.mkdir(outSetUpLater, { recursive: true });

  const summary: Record<string, unknown> = { label, engine, device, lang, path1: {}, path2: {} };

  // ==========================================================================
  // PATH 1: Completely fresh home -> Setup WITH loopback API-key provider (real engine fetch!)
  // ==========================================================================
  {
    const holdEngine = process.env.FTM_HOLD_ENGINE === '1';
    const useInstallShHome = process.env.FTM_USE_INSTALL_SH_HOME === '1';
    const { ready, stop } = await startFreshHome({ holdEngine, useInstallShHome });
    const log: ErrorLog = { consoleErrors: [], pageErrors: [], http5xx: [], http4xx: [] };
    const faults: string[] = [];
    const notes: Record<string, unknown> = { version: ready.version, holdEngine, useInstallShHome };
    let page: Page | null = null;
    try {
      expect(ready.version).toBe(process.env.TARGET_VERSION || '3.3.0rc9');
      const ctx = await makeCleanContext(browser, device, lang);
      page = await ctx.newPage();
      attachTrackers(page, 'P1', log);

      // 1. Open base URL — ONLY typed URL in the entire walk! Page must open Setup by itself.
      await page.goto(ready.base_url, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      await expect(page.locator('header').first()).toBeVisible({ timeout: 20_000 });
      await expect(page.locator('[data-setup-screen], .onboarding-shell').first(), 'Fresh install must open Setup automatically').toBeVisible({ timeout: 20_000 });
      const s01 = await captureScreen(page, outWithProvider, '01-intro-initial');
      notes['initialUrl'] = s01.url;

      // 2. Choose language by clicks in SetupHeader
      await selectLanguageByClicks(page, lang);
      await captureScreen(page, outWithProvider, '02-intro-lang-selected');

      // 3. Click Get started / 立即开始 -> Providers screen (real Model Hub engine starts fetching!)
      const startBtn = page.getByRole('button', { name: lang === 'zh' ? /立即开始/ : /Get started/i }).first();
      await startBtn.click();
      await expect(page.getByText(lang === 'zh' ? /添加模型供应商/ : /Add model providers/i).first()).toBeVisible({ timeout: 20_000 });
      const s03 = await captureScreen(page, outWithProvider, '03-providers-initial');
      notes['providersInitialSawEngineState'] = /正在安装|正在启动|Installing|Starting|模型网关|Model Hub/i.test(s03.text);

      if (holdEngine) {
        // #7239 genuine held-engine proof: wait until EngineHoldProxy has actually received the engine download
        // request (and is holding it open!), confirm UI is still loading/downloading, click "添加更多 / Add more"
        // and save API key BEFORE releasing the engine download!
        await expect
          .poll(async () => {
            const info = await ctrlGet<{ engine_request_seen?: boolean; engine_hold_active?: boolean }>(ready.control_url, '/__control/info');
            return Boolean(info.engine_request_seen && info.engine_hold_active);
          }, { timeout: 30_000, intervals: [300], message: 'EngineHoldProxy must observe active engine download request in flight' })
          .toBe(true);
        // Wait for the visible downloading banner ("正在下载模型要用的组件…" / "Downloading") before clicking Add more!
        await expect(
          page.getByText(lang === 'zh' ? /正在下载模型要用的组件|正在下载/ : /Downloading|downloading/i).first(),
          '#7239 hold-engine cell MUST visibly show downloading progress before API key is typed',
        ).toBeVisible({ timeout: 25_000 });
        const preDialogText = await page.evaluate(() => document.body.innerText);
        const engineStillDownloadingBeforeKey = /正在下载|下载|正在安装|Downloading|downloading|Installing/i.test(preDialogText);
        expect(engineStillDownloadingBeforeKey, '#7239 hold-engine cell MUST prove engine is still downloading before API key is typed').toBe(true);
        notes['keyBeforeEngine7239'] = { engineStillDownloadingBeforeKey, holdEngine: true, proxyHeldDuringKeySave: true };
        await captureScreen(page, outWithProvider, '06-providers-before-add-7239');

        const addMoreCard = page.locator('button').filter({ hasText: lang === 'zh' ? /添加更多/ : /Add more/i }).first();
        await expect(addMoreCard, '#7239: Add more (订阅 / API Key) card must be enabled while engine is still downloading').toBeEnabled({ timeout: 15_000 });
        await addMoreCard.click();
        await page.waitForTimeout(400);
        if ((await page.locator('[role="dialog"]').count()) === 0) {
          await addMoreCard.click();
        }
        const holdOutcome = await fillCustomApiKeyInDialog(
          page,
          ready.standin_url,
          ready.standin_key,
          outWithProvider,
          '07-setup',
          0,
          async () => ctrlPost(ready.control_url, '/__control/release-engine', {}),
        );
        notes['keyBeforeEngine7239'] = {
          engineStillDownloadingBeforeKey,
          holdEngine: true,
          proxyHeldDuringKeySave: true,
          closedWhileEngineHeld: holdOutcome.closedWhileEngineHeld,
          heldWaitStatusSnippet: (holdOutcome.heldWaitStatusText || '').slice(0, 400),
          engineReleaseReceipt: holdOutcome.releaseReceipt,
        };
        await expect(page.getByText(lang === 'zh' ? /已接入模型网关|已保存|已连接|个模型/ : /In Model Hub|Saved|Connected|\d+ model/i).first(), 'Provider card must show In Model Hub / Saved / Connected after engine finishes').toBeVisible({ timeout: 120_000 });
        await captureScreen(page, outWithProvider, '08-providers-connected');
      } else {
        // 4. Press Back to intro -> confirm intro -> go forward to providers again!
        const backIntroBtn = page.getByRole('button', { name: lang === 'zh' ? /返回介绍/ : /Back to introduction/i }).first();
        await expect(backIntroBtn, 'Providers screen must offer Back to intro button').toBeEnabled({ timeout: 15_000 });
        await page.waitForTimeout(600);
        await backIntroBtn.click();
        await expect(page.getByRole('button', { name: lang === 'zh' ? /立即开始/ : /Get started/i }).first()).toBeVisible({ timeout: 15_000 });
        await captureScreen(page, outWithProvider, '04-back-to-intro');
        await page.waitForTimeout(500);
        await page.getByRole('button', { name: lang === 'zh' ? /立即开始/ : /Get started/i }).first().click();
        await expect(page.getByText(lang === 'zh' ? /添加模型供应商/ : /Add model providers/i).first()).toBeVisible({ timeout: 20_000 });

        // 5. Mid-setup reload on Providers screen -> verify comes back with chosen language intact!
        await page.reload({ waitUntil: 'domcontentloaded' });
        await expect(page.locator('.onboarding-shell').first()).toBeVisible({ timeout: 20_000 });
        const s05 = await captureScreen(page, outWithProvider, '05-after-mid-setup-reload');
        const stayedOnProvidersAfterReload = (lang === 'zh' ? /添加模型供应商/ : /Add model providers/i).test(s05.text);
        const langKeptAfterReload = lang === 'zh' ? /模型|开始/.test(s05.text) : /provider|Get started/i.test(s05.text);
        expect(langKeptAfterReload, 'Reload mid-setup must preserve chosen language').toBe(true);
        notes['midReload1'] = { stayedOnProvidersAfterReload, langKeptAfterReload, url: s05.url };
        if (!stayedOnProvidersAfterReload) {
          await page.getByRole('button', { name: lang === 'zh' ? /立即开始/ : /Get started/i }).first().click();
          await expect(page.getByText(lang === 'zh' ? /添加模型供应商/ : /Add model providers/i).first()).toBeVisible({ timeout: 20_000 });
        }

        // 6. Open Add subscription or API Key -> enter API Key -> save!
        const tEng0 = Date.now();
        const addSourceBtn = page.getByRole('button', { name: lang === 'zh' ? /添加订阅或 API Key/ : /Add subscription or API Key/i }).first();
        await expect(addSourceBtn, '#7239: Add subscription or API Key button must be enabled immediately even while engine downloads').toBeEnabled({ timeout: 25_000 });
        const engineButtonWaitMs = Date.now() - tEng0;
        const preDialogText = await page.evaluate(() => document.body.innerText);
        const engineStillDownloadingBeforeKey = /正在安装|正在启动|下载|Installing|Starting|downloading/i.test(preDialogText);
        notes['keyBeforeEngine7239'] = { engineButtonWaitMs, engineStillDownloadingBeforeKey, holdEngine: false };
        await captureScreen(page, outWithProvider, '06-providers-before-add-7239');

        await addSourceBtn.click();
        await fillCustomApiKeyInDialog(page, ready.standin_url, ready.standin_key, outWithProvider, '07-setup');
        await expect(page.getByText(lang === 'zh' ? /已接入模型网关|已保存|已连接|个模型/ : /In Model Hub|Saved|Connected|\d+ model/i).first(), 'Provider card must show In Model Hub / Saved / Connected').toBeVisible({ timeout: 120_000 });
        await captureScreen(page, outWithProvider, '08-providers-connected');
      }

      // 8. Mid-setup reload AFTER adding provider -> verify provider stays connected & language stays intact!
      await page.reload({ waitUntil: 'domcontentloaded' });
      await expect(page.locator('.onboarding-shell').first()).toBeVisible({ timeout: 20_000 });
      const s09 = await captureScreen(page, outWithProvider, '09-providers-after-reload-with-key');
      const stayedOnProvidersWithKey = (lang === 'zh' ? /已接入模型网关|已连接|继续，选择 AI 助手/ : /In Model Hub|Connected|Continue to assistants/i).test(s09.text);
      notes['midReload2WithKey'] = { stayedOnProvidersWithKey, url: s09.url };
      if (!stayedOnProvidersWithKey) {
        await page.getByRole('button', { name: lang === 'zh' ? /立即开始/ : /Get started/i }).first().click();
      }
      await expect(page.getByRole('button', { name: lang === 'zh' ? /继续，选择 AI 助手/ : /Continue to assistants/i }).first()).toBeEnabled({ timeout: 20_000 });

      // 9. Continue to Assistants screen
      await page.getByRole('button', { name: lang === 'zh' ? /继续，选择 AI 助手/ : /Continue to assistants/i }).first().click();
      await expect(page.getByText(lang === 'zh' ? /选择你的 AI 助手/ : /Choose your AI assistants/i).first()).toBeVisible({ timeout: 20_000 });
      await captureScreen(page, outWithProvider, '10-assistants-initial');

      // 10. Exercise "Re-scan" and "More assistants" expand & collapse (UI lead rule #4: press every drawn button!)
      const rescanBtn = page.getByRole('button', { name: lang === 'zh' ? /重新扫描|重新检测/ : /Re-scan|Rescan/i }).first();
      if ((await rescanBtn.count()) > 0 && (await rescanBtn.isVisible()) && (await rescanBtn.isEnabled())) {
        await rescanBtn.click();
        await page.waitForTimeout(400);
      }
      const moreBtn = page.getByRole('button', { name: lang === 'zh' ? /展开更多助手|更多助手|展开/ : /Show more assistants|More assistants|Show/i }).first();
      if ((await moreBtn.count()) > 0 && (await moreBtn.isVisible())) {
        await moreBtn.click();
        await captureScreen(page, outWithProvider, '11a-assistants-more-open');
        const hideBtn = page.getByRole('button', { name: lang === 'zh' ? /收起更多助手|收起/ : /Hide more assistants|Hide/i }).first();
        if ((await hideBtn.count()) > 0 && (await hideBtn.isVisible())) await hideBtn.click();
      }

      // 10b. Pick Vibey's recommended model (Claude Sonnet 4.5) so Enter workspace becomes enabled!
      const pickModelBtn = page.locator('button').filter({ hasText: /Claude Sonnet 4\.5|claude-sonnet-4-5/i }).first();
      await expect(pickModelBtn, 'Assistants screen must offer Claude Sonnet 4.5 model button for Vibey').toBeVisible({ timeout: 25_000 });
      await pickModelBtn.click();
      const enterBtnCheck = page.getByRole('button', { name: lang === 'zh' ? /进入工作台/ : /Enter workspace/i }).first();
      await expect(enterBtnCheck, 'Enter workspace button must be enabled after picking Vibey model').toBeEnabled({ timeout: 20_000 });
      await captureScreen(page, outWithProvider, '11b-assistants-model-picked');

      // 11. Press Back to providers -> verify provider still in Model Hub -> go forward to assistants -> model still chosen!
      const backProvBtn = page.getByRole('button', { name: lang === 'zh' ? /返回供应商/ : /Back to providers/i }).first();
      await expect(backProvBtn, 'Assistants screen must offer Back to providers button').toBeEnabled({ timeout: 15_000 });
      await page.waitForTimeout(500);
      await backProvBtn.click();
      await expect(page.getByText(lang === 'zh' ? /已接入模型网关|已连接|个模型/ : /In Model Hub|Connected|\d+ model/i).first()).toBeVisible({ timeout: 15_000 });
      await captureScreen(page, outWithProvider, '12-back-to-providers');
      await page.waitForTimeout(500);
      await page.getByRole('button', { name: lang === 'zh' ? /继续，选择 AI 助手/ : /Continue to assistants/i }).first().click();
      await expect(page.getByText(lang === 'zh' ? /选择你的 AI 助手/ : /Choose your AI assistants/i).first()).toBeVisible({ timeout: 20_000 });

      // 12. Enter workspace -> Remote Access optional step -> skip remote access!
      const enterBtn = page.getByRole('button', { name: lang === 'zh' ? /进入工作台/ : /Enter workspace/i }).first();
      await expect(enterBtn, 'Enter workspace button must still be enabled after Back->Continue').toBeEnabled({ timeout: 20_000 });
      await enterBtn.click();

      const remoteSkipBtn = page.getByRole('button', { name: lang === 'zh' ? /以后再说，进入工作台|进入工作台/ : /Later, go to the workbench|Go to the workbench/i }).first();
      await expect(remoteSkipBtn, 'Fresh unpaired browser must offer optional Remote Access step with skip button').toBeVisible({ timeout: 20_000 });
      await captureScreen(page, outWithProvider, '13-remote-access');
      await remoteSkipBtn.click();

      // 13. Land in Workbench / Main chat! (Home composer uses <textarea>, chat page uses [contenteditable="true"])
      await expect(page.locator('textarea, [contenteditable="true"]').first(), 'Skipping remote access must land on Workbench with composer ready').toBeVisible({ timeout: 25_000 });
      await captureScreen(page, outWithProvider, '14-workbench-landed');

      // 14. Impatient 1st message the moment composer allows it -> record wait time & waiting state!
      const msg1 = lang === 'zh' ? 'FTM_FIRST_MSG 你好，这是新用户的第一条消息' : 'FTM_FIRST_MSG Hello, this is a new user first message';
      const tSend1 = Date.now();
      await sendComposerMessage(page, msg1);
      const waitingSnap = await captureScreen(page, outWithProvider, '15-first-msg-waiting');
      const firstReplyWaitMs = await waitForStandinReply(page, 'FTM_FIRST_MSG', 90_000);
      const firstTotalMs = Date.now() - tSend1;
      const c1 = await countExchanges(page, 'FTM_FIRST_MSG');
      expect(c1, '1st message must appear once and be answered once by standin').toEqual({ userCount: 1, replyCount: 1 });
      await captureScreen(page, outWithProvider, '16-first-msg-answered');
      notes['firstMessage'] = { firstReplyWaitMs, firstTotalMs, counts: c1, waitingPreview: waitingSnap.text.slice(0, 300) };

      // 15. Reload -> verify 1st message & answer still stand once -> send 2nd message!
      await page.reload({ waitUntil: 'domcontentloaded' });
      await expect(page.locator('main [data-message-id]').filter({ hasText: /FTM_(?:PARTNER_)?REPLY::[^\n]*FTM_FIRST_MSG/ }).first()).toBeVisible({ timeout: 25_000 });
      expect(await countExchanges(page, 'FTM_FIRST_MSG'), 'After reload 1st exchange must still stand 1:1').toEqual({ userCount: 1, replyCount: 1 });
      await captureScreen(page, outWithProvider, '17-after-reload');

      const msg2 = lang === 'zh' ? 'FTM_SECOND_MSG 这是刷新后的第二条消息' : 'FTM_SECOND_MSG Second message after reload';
      await sendComposerMessage(page, msg2);
      const secondReplyWaitMs = await waitForStandinReply(page, 'FTM_SECOND_MSG', 60_000);
      const c2 = await countExchanges(page, 'FTM_SECOND_MSG');
      expect(c2, '2nd message must appear once and be answered once by standin').toEqual({ userCount: 1, replyCount: 1 });
      await captureScreen(page, outWithProvider, '18-second-msg-answered');
      notes['secondMessage'] = { secondReplyWaitMs, counts: c2 };

      const errAudit = auditErrors(log);
      notes['errorAudit'] = errAudit;
      if (errAudit.unexpected5xx.length) faults.push(`Path1 unexpected5xx: ${JSON.stringify(errAudit.unexpected5xx)}`);
      if (errAudit.unexpected4xx.length) faults.push(`Path1 unexpected4xx: ${JSON.stringify(errAudit.unexpected4xx)}`);
      if (errAudit.unexpectedConsole.length) faults.push(`Path1 unexpectedConsole: ${JSON.stringify(errAudit.unexpectedConsole)}`);
      if (errAudit.pageErrors.length) faults.push(`Path1 pageErrors: ${JSON.stringify(errAudit.pageErrors)}`);

      await ctx.close();
      summary['path1'] = { faults, notes };
      await fs.writeFile(path.join(outWithProvider, 'report-path1.json'), JSON.stringify({ label, faults, notes, log }, null, 2), 'utf-8');
      expect(faults, `Path 1 faults: ${faults.join(' | ')}`).toEqual([]);
    } catch (err) {
      if (page) await captureScreen(page, outWithProvider, 'failure-path1').catch(() => {});
      if (!faults.length) faults.push(`Uncaught: ${err instanceof Error ? err.message : String(err)}`);
      await fs.writeFile(path.join(outWithProvider, 'report-path1.json'), JSON.stringify({ label, faults, notes, log }, null, 2), 'utf-8');
      throw err;
    } finally {
      await stop();
    }
  }

  // ==========================================================================
  // PATH 2: Brand-new empty home -> "Set up later" -> 1st message -> click offered button -> add provider -> return to SAME chat -> answers!
  // ==========================================================================
  {
    const { ready, stop } = await startFreshHome();
    const log: ErrorLog = { consoleErrors: [], pageErrors: [], http5xx: [], http4xx: [] };
    const faults: string[] = [];
    const notes: Record<string, unknown> = { version: ready.version };
    let page: Page | null = null;
    try {
      const ctx = await makeCleanContext(browser, device, lang);
      page = await ctx.newPage();
      attachTrackers(page, 'P2', log);

      await page.goto(ready.base_url, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      await expect(page.locator('.onboarding-shell').first()).toBeVisible({ timeout: 20_000 });
      await selectLanguageByClicks(page, lang);
      await page.getByRole('button', { name: lang === 'zh' ? /立即开始/ : /Get started/i }).first().click();
      await expect(page.getByText(lang === 'zh' ? /添加模型供应商/ : /Add model providers/i).first()).toBeVisible({ timeout: 20_000 });

      // Click "稍后再配" / "Set up later"
      const laterBtn = page.getByRole('button', { name: lang === 'zh' ? /稍后再配/ : /Set up later/i }).first();
      await expect(laterBtn, 'Providers screen must offer Set up later / 稍后再配 button').toBeVisible({ timeout: 25_000 });
      await captureScreen(page, outSetUpLater, 'L01-providers-later');
      await laterBtn.click();

      // Skip optional Remote Access screen (strictly wait for it to mount — never use isVisible({timeout})!)
      const remoteSkipBtn = page.getByRole('button', { name: lang === 'zh' ? /以后再说，进入工作台|进入工作台/ : /Later, go to the workbench|Go to the workbench/i }).first();
      await expect(remoteSkipBtn, 'Set up later must reach optional Remote Access step with skip button').toBeVisible({ timeout: 20_000 });
      await captureScreen(page, outSetUpLater, 'L02-remote-access');
      await remoteSkipBtn.click();

      // Land on Home without a provider -> wait for hydration to settle showing the no-model prompt (`去接模型` / `Add a model`)!
      await page.waitForTimeout(2000);
      await captureScreen(page, outSetUpLater, 'L02b-after-skip-remote');
      const noModelBtnRe = lang === 'zh' ? /去接模型|去添加/ : /Add a model|Add one/i;
      await expect(page.locator('button, a').filter({ hasText: noModelBtnRe }).first(), 'Set up later must display no-model prompt & action button on Home').toBeVisible({ timeout: 25_000 });
      const sL03 = await captureScreen(page, outSetUpLater, 'L03-later-home-no-model');
      const homeComposerDisabled = await page.locator('textarea, [contenteditable="true"]').first().isDisabled().catch(() => false);
      const homePlaceholder = await page.locator('textarea, [contenteditable="true"]').first().getAttribute('placeholder').catch(() => null);
      notes['laterHomeState'] = { homeComposerDisabled, homePlaceholder, url: sL03.url };

      // Open main partner chat (`歪比`/`Vibey`) by click to check how the chat itself behaves without a provider!
      if (device === 'desktop') {
        const deskPartner = page.locator('aside button[aria-label="歪比"], aside button[aria-label="Vibey"], aside button[aria-label*="歪比"], aside button[aria-label*="Vibey"]').first();
        await expect(deskPartner, 'Desktop sidebar must show main partner avatar button').toBeVisible({ timeout: 15_000 });
        await deskPartner.click();
      } else {
        // The partner's round button in the bottom bar opens the main chat itself, where a message may wait for a model.
        await page.locator('nav button[aria-label="歪比"], nav button[aria-label*="歪比"], nav button[aria-label*="Vibey"]').locator('visible=true').first().click();
        await expect.poll(() => new URL(page!.url()).pathname, { timeout: 15_000 }).toBe('/chat/ses_main');
      }
      await page.waitForTimeout(600);
      const sL04Pre = await captureScreen(page, outSetUpLater, 'L04a-later-main-chat-no-model');
      const chatComposer = page.locator('textarea, [contenteditable="true"]').first();
      const chatComposerCount = await chatComposer.count();
      const chatComposerDisabled =
        chatComposerCount === 0
        || (await chatComposer.isDisabled().catch(() => false))
        || (await chatComposer.getAttribute('aria-disabled').catch(() => null)) === 'true';
      let noticeBtn = page.locator('main button, main a').filter({ hasText: lang === 'zh' ? /去接模型|添加供应商|添加模型|去添加|前往添加|模型网关|模型设置|设置模型|前往模型/ : /Add a model|Add one|Add provider|Add a provider|Connect a model|Model Hub|Models|Set up|Configure/i }).first();
      let sentNoModelPreMessage = false;

      if (!chatComposerDisabled) {
        // #7465: Path 2 CAN send a message before a provider is connected!
        // Assert: NO "Send now" / "立即发送" in the queue strip, exact waitsForModelHint shown,
        // and after adding the provider the message is answered ONCE BY ITSELF without a press!
        const laterMsg1 = lang === 'zh' ? 'FTM_LATER_NO_PROVIDER 没配模型先发第一条' : 'FTM_LATER_NO_PROVIDER First message before provider';
        await sendComposerMessage(page, laterMsg1);
        sentNoModelPreMessage = true;
        const expectedHint = lang === 'zh'
          ? '接上模型后自动发送。在那之前，可以撤回或移除。'
          : 'Sent by itself once a model is connected. Until then you can recall or remove it.';
        await expect(page.getByText(expectedHint, { exact: false }).first(), '#7465: Queue strip must show waitsForModelHint').toBeVisible({ timeout: 30_000 });
        await expect(
          page.getByRole('button', { name: lang === 'zh' ? /^立即发送$/ : /^Send now$/i }),
          '#7465: Queue strip for waits_for_model must NOT show Send now / 立即发送',
        ).toHaveCount(0);
        await expect(noticeBtn, '#7465: Queue strip must offer Connect a model / 去接模型 button').toBeVisible({ timeout: 15_000 });
        const sL04 = await captureScreen(page, outSetUpLater, 'L04b-later-first-msg-waits-for-model');
        notes['laterMainChatBehavior'] = {
          composerAllowedSend: true,
          waitsForModelHintSeen: true,
          sendNowButtonCount: 0,
          screenTextSnippet: sL04.text.slice(0, 600),
        };
      } else {
        // Product intentionally closes/disables composer without a model & offers `去接模型 >` / `Add a model >` right in the composer!
        const chatPlaceholder = chatComposerCount > 0 ? await chatComposer.getAttribute('placeholder').catch(() => null) : null;
        await expect(noticeBtn, 'Disabled no-model composer must offer 去接模型 / Add a model button').toBeVisible({ timeout: 15_000 });
        notes['laterMainChatBehavior'] = {
          composerAllowedSend: false,
          composerDisabled: true,
          placeholder: chatPlaceholder,
          screenTextSnippet: sL04Pre.text.slice(0, 600),
        };
      }

      const noticeBtnText = ((await noticeBtn.textContent()) || '').trim();
      const sameChatUrlBefore = page.url();
      notes['laterNoticeBtn'] = { noticeBtnText, sameChatUrlBefore };

      // Click the offered button -> verify it leads to the right Models / Model Hub screen!
      await noticeBtn.click();
      await expect.poll(() => new URL(page!.url()).pathname, { timeout: 15_000, message: 'No-model action button must navigate to Models/Settings' }).not.toBe(new URL(sameChatUrlBefore).pathname);
      // Wait for Models page to finish Loading... and show "+ Add API key" / "+ 添加 API Key" before capturing L05!
      const addKeyInSettingsBtn = page.getByRole('button', { name: lang === 'zh' ? /添加 API Key/ : /Add API key/i }).first();
      await expect(addKeyInSettingsBtn, 'Destination Models screen must offer Add API Key button').toBeEnabled({ timeout: 180_000 });
      const sL05 = await captureScreen(page, outSetUpLater, 'L05-later-button-destination');
      notes['laterButtonDestination'] = { url: sL05.url };

      // Add loopback Anthropic API-key provider RIGHT THERE by clicks only!
      const settingsDialogsBase = await page.locator('[role="dialog"]').count();
      await addKeyInSettingsBtn.click();
      await fillCustomApiKeyInDialog(page, ready.standin_url, ready.standin_key, outSetUpLater, 'L06-settings', settingsDialogsBase);
      await expect(page.getByText(/127\.0\.0\.1|claude-sonnet-4-5|Claude Sonnet 4\.5|已接入|可用|Connected|In Model Hub|Ready/i).first()).toBeVisible({ timeout: 30_000 });
      await captureScreen(page, outSetUpLater, 'L07a-later-provider-added');

      // Check if Vibey's routing list still needs the model added (`添加模型` / `Add model`) and record that fact!
      const addModelToVibeyBtn = page.getByRole('button', { name: lang === 'zh' ? /^添加模型$/ : /^Add model$/i }).first();
      const vibeyNeededExplicitModelAdd = (await addModelToVibeyBtn.count()) > 0 && (await addModelToVibeyBtn.isVisible());
      notes['vibeyNeededExplicitModelAddInSettings'] = vibeyNeededExplicitModelAdd;
      if (vibeyNeededExplicitModelAdd) {
        await addModelToVibeyBtn.click();
        await expect(page.locator('[role="dialog"]')).toHaveCount(settingsDialogsBase + 1, { timeout: 12_000 });
        const modelDlg = page.locator('[role="dialog"]').last();
        await expect(modelDlg, 'Add model dialog must open for Vibey').toBeVisible({ timeout: 12_000 });
        await captureScreen(page, outSetUpLater, 'L07b-add-model-dialog');
        const modelCb = modelDlg.getByRole('checkbox', { name: /claude-sonnet-4-5|Claude Sonnet 4\.5/i }).first();
        await expect(modelCb, 'Add model dialog must list claude-sonnet-4-5 from standin provider').toBeVisible({ timeout: 15_000 });
        await modelCb.click();
        const saveModelBtn = modelDlg.locator('button').filter({ hasText: /^(添加|保存|确认|完成|Add|Save|Confirm|Done)/i }).last();
        await expect(saveModelBtn).toBeEnabled({ timeout: 10_000 });
        await saveModelBtn.click();
        await expect(page.locator('[role="dialog"]'), 'Add model dialog must close after assigning claude-sonnet-4-5 to Vibey').toHaveCount(settingsDialogsBase, { timeout: 20_000 });
        await captureScreen(page, outSetUpLater, 'L07c-vibey-model-assigned');
      }

      // Return to the SAME main chat by clicks only (NO page.goto!)
      if (device === 'desktop') {
        const backToApp = page.getByRole('button', { name: lang === 'zh' ? /返回应用|关闭设置/ : /Back to app|Close settings/i }).first();
        if ((await backToApp.count()) > 0 && (await backToApp.isVisible())) {
          await backToApp.click();
          await page.waitForTimeout(400);
        }
        const partnerBtn = page.locator('aside button[aria-label="歪比"], aside button[aria-label="Vibey"], aside button[aria-label*="歪比"], aside button[aria-label*="Vibey"]').first();
        await expect(partnerBtn, 'Desktop sidebar must offer main partner avatar button to return to same chat').toBeVisible({ timeout: 15_000 });
        await partnerBtn.click();
      } else {
        // On phone Settings -> Models: exit Settings cleanly via SettingsLayout's exact mobile back arrows:
        // Level 1 (/settings/models -> /settings): aria-label="All settings" / "全部设置" (<a href="/settings">)
        // Level 2 (/settings -> /): aria-label="Back to Workbench" / "返回工作台" (<a href="/"> or <button>)
        for (let step = 0; step < 4; step++) {
          if (!new URL(page.url()).pathname.startsWith('/settings')) break;
          const exitBtn = page
            .locator('a[aria-label="Back to Workbench"], button[aria-label="Back to Workbench"], a[aria-label="返回工作台"], button[aria-label="返回工作台"], a[aria-label="Back to Avibe"], button[aria-label="Back to Avibe"], a[aria-label="返回应用"], button[aria-label="返回应用"], a[aria-label="All settings"], button[aria-label="All settings"], a[aria-label="全部设置"], button[aria-label="全部设置"]')
            .locator('visible=true')
            .first();
          await expect(exitBtn, 'Phone Settings must offer visible mobile Back arrow (All settings / Back to Workbench)').toBeVisible({ timeout: 10_000 });
          await exitBtn.click();
          await page.waitForTimeout(500);
        }
        await expect.poll(() => !new URL(page!.url()).pathname.startsWith('/settings'), { timeout: 10_000, message: 'Phone must exit /settings back to Workbench' }).toBe(true);
        if (new URL(page.url()).pathname !== '/chat/ses_main') {
          await page.locator('nav button[aria-label="歪比"], nav button[aria-label*="歪比"], nav button[aria-label*="Vibey"]').locator('visible=true').first().click();
          await expect.poll(() => new URL(page!.url()).pathname, { timeout: 15_000 }).toBe('/chat/ses_main');
        }
      }

      const enabledComposerAfter = page.locator('textarea, [contenteditable="true"]').first();
      await expect(enabledComposerAfter, 'After adding provider, returning to main chat must enable the composer').toBeEnabled({ timeout: 25_000 });
      await captureScreen(page, outSetUpLater, 'L08-later-back-in-same-chat');

      if (sentNoModelPreMessage) {
        // #7465: Pre-model message MUST be answered ONCE BY ITSELF without pressing Send now, BEFORE FTM_LATER_FIXED is sent!
        const autoReplyWaitMs = await waitForStandinReply(page, 'FTM_LATER_NO_PROVIDER', 90_000);
        const cAuto = await countExchanges(page, 'FTM_LATER_NO_PROVIDER');
        expect(cAuto, '#7465: Pre-model message must appear once and be answered once automatically without press').toEqual({ userCount: 1, replyCount: 1 });
        // Count his row and the answer directly on the server (/api/sessions/<sid>/messages)!
        const sidMatch = /\/chat\/([^/?#]+)/.exec(page.url());
        let serverCounts: Record<string, unknown> = { sessionId: sidMatch ? sidMatch[1] : null };
        if (sidMatch) {
          const msgRes = await page.request.get(`${ready.base_url}/api/sessions/${sidMatch[1]}/messages`);
          expect(msgRes.status(), 'Server messages API must return 200').toBe(200);
          const msgBody = await msgRes.json();
          const rows: Array<{ author?: string; content_text?: string; text?: string }> = msgBody.messages || msgBody.items || [];
          const userRows = rows.filter((r) => r.author === 'user' && String(r.content_text ?? r.text ?? '').includes('FTM_LATER_NO_PROVIDER'));
          const replyRows = rows.filter((r) => r.author !== 'user' && /FTM_(?:PARTNER_)?REPLY::[^\n]*FTM_LATER_NO_PROVIDER/.test(String(r.content_text ?? r.text ?? '')));
          serverCounts = { sessionId: sidMatch[1], serverUserRows: userRows.length, serverReplyRows: replyRows.length };
          expect(userRows.length, '#7465: Server must hold exactly 1 user row for FTM_LATER_NO_PROVIDER').toBe(1);
          expect(replyRows.length, '#7465: Server must hold exactly 1 reply row for FTM_LATER_NO_PROVIDER').toBe(1);
        }
        await captureScreen(page, outSetUpLater, 'L08b-later-auto-answered-without-press');
        notes['laterAutoAnsweredBeforeFixed'] = { autoReplyWaitMs, domCounts: cAuto, serverCounts };
      }

      // Send message in the SAME chat -> verify it NOW answers with stand-in's own word!
      const laterMsg2 = lang === 'zh' ? 'FTM_LATER_FIXED 配好供应商后在同一对话回答' : 'FTM_LATER_FIXED Answer in same chat after adding provider';
      await sendComposerMessage(page, laterMsg2);
      const laterReplyWaitMs = await waitForStandinReply(page, 'FTM_LATER_FIXED', 90_000);
      const cLater = await countExchanges(page, 'FTM_LATER_FIXED');
      expect(cLater, 'After adding provider, same chat must answer once with standin word').toEqual({ userCount: 1, replyCount: 1 });
      await captureScreen(page, outSetUpLater, 'L09-later-same-chat-answered');
      notes['laterAnsweredAfterProvider'] = { laterReplyWaitMs, counts: cLater };

      const errAudit = auditErrors(log);
      notes['errorAudit'] = errAudit;
      if (errAudit.unexpected5xx.length) faults.push(`Path2 unexpected5xx: ${JSON.stringify(errAudit.unexpected5xx)}`);
      if (errAudit.unexpected4xx.length) faults.push(`Path2 unexpected4xx: ${JSON.stringify(errAudit.unexpected4xx)}`);
      if (errAudit.unexpectedConsole.length) faults.push(`Path2 unexpectedConsole: ${JSON.stringify(errAudit.unexpectedConsole)}`);
      if (errAudit.pageErrors.length) faults.push(`Path2 pageErrors: ${JSON.stringify(errAudit.pageErrors)}`);

      await ctx.close();
      summary['path2'] = { faults, notes };
      await fs.writeFile(path.join(outSetUpLater, 'report-path2.json'), JSON.stringify({ label, faults, notes, log }, null, 2), 'utf-8');
      expect(faults, `Path 2 faults: ${faults.join(' | ')}`).toEqual([]);
    } catch (err) {
      if (page) await captureScreen(page, outSetUpLater, 'failure-path2').catch(() => {});
      if (!faults.length) faults.push(`Uncaught: ${err instanceof Error ? err.message : String(err)}`);
      await fs.writeFile(path.join(outSetUpLater, 'report-path2.json'), JSON.stringify({ label, faults, notes, log }, null, 2), 'utf-8');
      throw err;
    } finally {
      await stop();
    }
  }

  await fs.writeFile(path.join(outRoot, 'report-ftm-summary.json'), JSON.stringify(summary, null, 2), 'utf-8');
});

// ============================================================================
// TEST 2: Negative-Control Proof (UI lead 48549 #6 — 1 intentional red check!)
// ============================================================================
test('FTM NegCtrl: poisoned standin reply MUST fail strict reply check while clean reply passes', async ({ browser }) => {
  test.setTimeout(420_000);
  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/ftm-reports', 'NegCtrl-Cr-Desktop-en');
  await fs.mkdir(outDir, { recursive: true });

  const { ready, stop } = await startFreshHome({ poisonReply: true });
  const results: Record<string, { passed: boolean; error?: string }> = {};
  try {
    const ctx = await makeCleanContext(browser, 'desktop', 'en');
    const page = await ctx.newPage();

    await page.goto(ready.base_url, { waitUntil: 'domcontentloaded', timeout: 25_000 });
    await selectLanguageByClicks(page, 'en');
    await page.getByRole('button', { name: /Get started/i }).first().click();
    const addSourceBtn = page.getByRole('button', { name: /Add subscription or API Key/i }).first();
    await expect(addSourceBtn).toBeEnabled({ timeout: 180_000 });
    await addSourceBtn.click();
    await fillCustomApiKeyInDialog(page, ready.standin_url, ready.standin_key, outDir, 'neg');
    await page.getByRole('button', { name: /Continue to assistants/i }).first().click();
    const negPickModel = page.locator('button').filter({ hasText: /Claude Sonnet 4\.5|claude-sonnet-4-5/i }).first();
    await expect(negPickModel).toBeVisible({ timeout: 20_000 });
    await negPickModel.click();
    const negEnter = page.getByRole('button', { name: /Enter workspace/i }).first();
    await expect(negEnter).toBeEnabled({ timeout: 20_000 });
    await negEnter.click();
    const remoteSkip = page.getByRole('button', { name: /Later, go to the workbench|Go to the workbench/i }).first();
    await expect(remoteSkip, 'NegCtrl: Remote Access skip button must appear').toBeVisible({ timeout: 20_000 });
    await remoteSkip.click();
    await expect(page.locator('textarea, [contenteditable="true"]').first()).toBeVisible({ timeout: 25_000 });

    // 1. Intentional RED: standin returns WRONG_UNRELATED_POISON_TEXT -> strict standin check MUST FAIL!
    await sendComposerMessage(page, 'FTM_NEGCTRL_POISON test poisoned reply');
    await expect(page.locator('main').getByText('WRONG_UNRELATED_POISON_TEXT', { exact: false }).first()).toBeVisible({ timeout: 45_000 });
    try {
      await waitForStandinReply(page, 'FTM_NEGCTRL_POISON', 3_000);
      results['poisoned_reply_must_go_red'] = { passed: true };
    } catch (e) {
      results['poisoned_reply_must_go_red'] = { passed: false, error: String(e).slice(0, 300) };
    }

    // 2. Clean control: turn poison off -> real matching reply MUST PASS!
    await ctrlPost(ready.control_url, '/__control/set-poison', { poison: false });
    await sendComposerMessage(page, 'FTM_NEGCTRL_CLEAN test clean reply');
    try {
      await waitForStandinReply(page, 'FTM_NEGCTRL_CLEAN', 45_000);
      results['clean_reply_must_pass'] = { passed: true };
    } catch (e) {
      results['clean_reply_must_pass'] = { passed: false, error: String(e).slice(0, 300) };
    }

    await captureScreen(page, outDir, 'negctrl-final');
    await ctx.close();
    await fs.writeFile(path.join(outDir, 'report-negctrl.json'), JSON.stringify({ results }, null, 2), 'utf-8');

    expect(results['poisoned_reply_must_go_red'].passed, 'Intentional fault (poisoned reply) MUST make check RED').toBe(false);
    expect(results['clean_reply_must_pass'].passed, 'Clean control reply MUST PASS').toBe(true);
  } finally {
    await stop();
  }
});
