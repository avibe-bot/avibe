import { type ChildProcess, spawn } from 'node:child_process';
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import en from '../../src/i18n/en.json' with { type: 'json' };
import zh from '../../src/i18n/zh.json' with { type: 'json' };
import { expect, test, type Page, type Request, type Response } from '../support/browserTest';
import {
  approveSyntheticIdpLogin,
  assertZeroLoopbackViolations,
  installBrowserLoopbackGuard,
  type HarnessInfo,
} from './harnessClient';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(HERE, '..', '..', '..');
const RC32_HARNESS_SCRIPT = path.join(REPO_ROOT, 'tests', 'e2e', 'drivers', 'rc32_pages_harness.py');
const ARTIFACT_ROOT = path.resolve(REPO_ROOT, 'ui', 'e2e', '.artifacts', 'rc32-pages');

type SeedMeta = {
  logs: string[];
  users: string[];
  channels: string[];
  device_name: string;
  skill_name: string;
  mcp_name: string;
  vault_names: string[];
  bind_code: string;
  vault_seeded: string[];
  vault_error: string | null;
};

type Rc32HarnessInfo = HarnessInfo & {
  rc32_control_url: string;
  seed_meta: SeedMeta;
};

type DirectProbeResult = {
  ui_port: number;
  tls_proxy_event_streams: Record<string, unknown>;
  probes: Record<string, { ok: boolean; status?: number; elapsed_ms: number; body_prefix?: string; error?: string }>;
};

class Rc32ManagedHarness {
  private child: ChildProcess | null = null;
  private tempDir: string | null = null;
  private stderrChunks: string[] = [];
  info!: Rc32HarnessInfo;

  async start(): Promise<Rc32HarnessInfo> {
    this.tempDir = await mkdtemp(path.join(tmpdir(), 'avibe-rc32-pages-'));
    const readyFile = path.join(this.tempDir, 'ready.json');
    const python = process.env.AVIBE_SMOKE_PYTHON || 'python3';
    const child = spawn(
      python,
      [RC32_HARNESS_SCRIPT, '--host-a', 'inst-a.localhost', '--host-b', 'inst-b.localhost', '--ready-file', readyFile],
      { cwd: REPO_ROOT, stdio: ['ignore', 'ignore', 'pipe'], env: { ...process.env } },
    );
    this.child = child;
    child.stderr?.on('data', (chunk: Buffer) => {
      if (this.stderrChunks.length < 250) this.stderrChunks.push(chunk.toString('utf8'));
    });

    const deadline = Date.now() + 90_000;
    while (Date.now() < deadline) {
      if (child.exitCode !== null) {
        await this.stop();
        throw new Error(`rc32 harness exited (${child.exitCode}): ${this.stderrChunks.join('').slice(-2000)}`);
      }
      try {
        const raw = await readFile(readyFile, 'utf8');
        if (raw.trim()) {
          this.info = JSON.parse(raw) as Rc32HarnessInfo;
          return this.info;
        }
      } catch {
        // Wait for ready file.
      }
      await new Promise((r) => setTimeout(r, 200));
    }
    await this.stop();
    throw new Error(`rc32 harness timed out after 90s: ${this.stderrChunks.join('').slice(-2000)}`);
  }

  async setIdpMode(mode: 'normal', consentUi = true): Promise<void> {
    const res = await fetch(`${this.info.control_url}/__control/idp-mode`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ mode, consent_ui: consentUi }),
    });
    if (!res.ok) throw new Error(`Failed to set IdP mode (${res.status})`);
  }

  async clearLogs(instanceTag: string): Promise<void> {
    const res = await fetch(`${this.info.rc32_control_url}/__rc32/clear-logs?instance=${encodeURIComponent(instanceTag)}`, {
      method: 'POST',
    });
    if (!res.ok) throw new Error(`Failed to clear logs (${res.status})`);
  }

  async directProbe(instanceTag: string): Promise<DirectProbeResult> {
    const res = await fetch(`${this.info.rc32_control_url}/__rc32/direct-probe?instance=${encodeURIComponent(instanceTag)}`);
    if (!res.ok) throw new Error(`Failed to run direct probe (${res.status})`);
    return await res.json() as DirectProbeResult;
  }

  async egressAudit(): Promise<{ count: number; attempts: Array<Record<string, unknown>> }> {
    const res = await fetch(`${this.info.control_url}/__control/egress-audit`);
    if (!res.ok) throw new Error(`Failed to read egress audit (${res.status})`);
    return await res.json() as { count: number; attempts: Array<Record<string, unknown>> };
  }

  async stop(): Promise<void> {
    const child = this.child;
    this.child = null;
    if (child && child.exitCode === null) {
      child.kill('SIGTERM');
      await new Promise<void>((resolve) => {
        const timer = setTimeout(() => {
          if (child.exitCode === null) child.kill('SIGKILL');
          resolve();
        }, 8_000);
        child.once('exit', () => {
          clearTimeout(timer);
          resolve();
        });
      });
    }
    if (this.tempDir) {
      await rm(this.tempDir, { recursive: true, force: true });
      this.tempDir = null;
    }
  }
}

type RequestLogEntry = {
  method: string;
  url: string;
  startedAtMs: number;
  finishedAtMs: number | null;
  durationMs: number | null;
  status: number | null;
  failure: string | null;
};

type PageDiagnostics = {
  consoleErrors: string[];
  proxyDrops: string[];
  knownConsoleNotices: string[];
  pageErrors: string[];
  httpErrors: Array<{ url: string; status: number; method: string }>;
  knownHttpErrors: Array<{ url: string; status: number; method: string }>;
};

type PageReport = {
  page: string;
  route: string;
  mode: 'seeded' | 'empty' | 'failed-retry' | 'negative-proof';
  seen: string[];
  faults: string[];
  proxyDrops: string[];
  consoleErrors: string[];
  knownConsoleNotices: string[];
  pageErrors: string[];
  httpErrors: Array<{ url: string; status: number; method: string }>;
  knownHttpErrors: Array<{ url: string; status: number; method: string }>;
  screenshots: string[];
  extra?: Record<string, unknown>;
};

const FORBIDDEN_LOAD_ERROR_SENTENCES = [
  en.waits.loadErrorInitial,
  en.waits.loadError,
  zh.waits.loadErrorInitial,
  zh.waits.loadError,
];

const DESKTOP_VIEWPORT = { width: 1280, height: 800 };
const PHONE_VIEWPORT = { width: 390, height: 844 };

function isProxyDropMessage(text: string): boolean {
  return (
    text.includes('net::ERR_TOO_MANY_RETRIES')
    || text.includes('TypeError: Load failed')
    || text.includes('due to access control checks')
    || text.includes('Unable to preload CSS')
  );
}

function attachDiagnostics(page: Page): {
  reset: () => void;
  snapshot: () => PageDiagnostics;
  allowStatus: (predicate: (url: string, status: number) => boolean) => () => void;
} {
  let consoleErrors: string[] = [];
  let proxyDrops: string[] = [];
  let knownConsoleNotices: string[] = [];
  let pageErrors: string[] = [];
  let httpErrors: Array<{ url: string; status: number; method: string }> = [];
  let knownHttpErrors: Array<{ url: string; status: number; method: string }> = [];
  const allowedPredicates: Array<(url: string, status: number) => boolean> = [];

  page.on('console', (msg) => {
    if (msg.type() !== 'error') return;
    const text = msg.text();
    if (text.includes('Viewport argument key "interactive-widget"')) {
      knownConsoleNotices.push(text);
      return;
    }
    if (isProxyDropMessage(text)) {
      proxyDrops.push(text);
      return;
    }
    consoleErrors.push(text);
  });
  page.on('pageerror', (err) => {
    const text = String(err);
    if (isProxyDropMessage(text)) {
      proxyDrops.push(`pageerror: ${text}`);
      return;
    }

    pageErrors.push(text);
  });
  page.on('response', (res: Response) => {
    const status = res.status();
    if (status >= 400) {
      const url = res.url();
      const allowed = allowedPredicates.some((fn) => fn(url, status));
      if (!allowed) {
        httpErrors.push({ url, status, method: res.request().method() });
      }
    }
  });

  return {
    reset: () => {
      consoleErrors = [];
      proxyDrops = [];
      knownConsoleNotices = [];
      pageErrors = [];
      httpErrors = [];
      knownHttpErrors = [];
    },
    snapshot: () => ({
      consoleErrors: [...consoleErrors],
      proxyDrops: [...proxyDrops],
      knownConsoleNotices: [...knownConsoleNotices],
      pageErrors: [...pageErrors],
      httpErrors: [...httpErrors],
      knownHttpErrors: [...knownHttpErrors],
    }),
    allowStatus: (predicate) => {
      allowedPredicates.push(predicate);
      return () => {
        const idx = allowedPredicates.indexOf(predicate);
        if (idx >= 0) allowedPredicates.splice(idx, 1);
      };
    },
  };
}

function attachRequestTracker(page: Page): {
  stop: () => RequestLogEntry[];
} {
  const t0 = Date.now();
  const entries: RequestLogEntry[] = [];
  const byReq = new WeakMap<Request, RequestLogEntry>();

  const onRequest = (req: Request) => {
    const entry: RequestLogEntry = {
      method: req.method(),
      url: req.url(),
      startedAtMs: Date.now() - t0,
      finishedAtMs: null,
      durationMs: null,
      status: null,
      failure: null,
    };
    byReq.set(req, entry);
    entries.push(entry);
  };
  const onResponse = (res: Response) => {
    const entry = byReq.get(res.request());
    if (entry) entry.status = res.status();
  };
  const onFinished = (req: Request) => {
    const entry = byReq.get(req);
    if (entry) {
      entry.finishedAtMs = Date.now() - t0;
      entry.durationMs = entry.finishedAtMs - entry.startedAtMs;
    }
  };
  const onFailed = (req: Request) => {
    const entry = byReq.get(req);
    if (entry) {
      entry.finishedAtMs = Date.now() - t0;
      entry.durationMs = entry.finishedAtMs - entry.startedAtMs;
      entry.failure = req.failure()?.errorText ?? 'failed';
    }
  };

  page.on('request', onRequest);
  page.on('response', onResponse);
  page.on('requestfinished', onFinished);
  page.on('requestfailed', onFailed);

  return {
    stop: () => {
      page.off('request', onRequest);
      page.off('response', onResponse);
      page.off('requestfinished', onFinished);
      page.off('requestfailed', onFailed);
      return entries;
    },
  };
}

async function signIn(page: Page, origin: string): Promise<void> {
  await page.goto(`${origin}/auth/login`, { waitUntil: 'domcontentloaded' });
  await approveSyntheticIdpLogin(page, origin);
  // Wait for the SPA post-login redirect (/ -> /chat/ses_main or workspace shell) to settle
  // so an immediate navigateSpa() never races the initial route transition or lazy chunk preloads.
  await page.waitForURL((u) => u.origin === origin && !u.pathname.startsWith('/auth/'), { timeout: 15_000 }).catch(() => {});
  await page.waitForLoadState('networkidle', { timeout: 10_000 }).catch(() => {});
  await page.waitForTimeout(1000);
  await page.waitForLoadState('networkidle', { timeout: 5_000 }).catch(() => {});
}

/** Navigate inside the already-mounted SPA via React Router popstate so static JS/CSS
 *  bundles stay cached and LoopbackTLSProxy is not hit by repeated 180-asset bursts. */
async function navigateSpa(page: Page, origin: string, route: string): Promise<void> {
  await page.waitForLoadState('networkidle', { timeout: 3_000 }).catch(() => {});
  await page.waitForTimeout(200);
  const currentOrigin = (() => {
    try {
      return new URL(page.url()).origin;
    } catch {
      return '';
    }
  })();
  if (currentOrigin !== origin) {
    await page.goto(`${origin}${route}`, { waitUntil: 'domcontentloaded' });
    return;
  }
  const push = async () => {
    await page.evaluate((nextRoute) => {
      window.history.pushState({}, '', nextRoute);
      window.dispatchEvent(new PopStateEvent('popstate'));
    }, route);
    await page.waitForTimeout(250);
  };
  await push();
  // Guard against any late redirect overwriting the requested route right after sign-in.
  const actualPath = (() => {
    try {
      return new URL(page.url()).pathname;
    } catch {
      return '';
    }
  })();
  if (actualPath !== route) {
    await push();
  }
  // If LoopbackTLSProxy dropped a lazy CSS chunk during SPA transition, Vite trips the
  // RouteErrorBoundary ("Reload to continue" + "Unable to preload CSS"), which stays mounted
  // across subsequent SPA navigations. Recover cleanly once via page.goto() — any real HTTP
  // >=400 status is still caught by httpErrors and reported as a fault.
  await page.waitForTimeout(200);
  const hitPreloadBoundary = await page
    .getByText('Unable to preload CSS', { exact: false })
    .isVisible()
    .catch(() => false);
  if (hitPreloadBoundary) {
    await page.goto(`${origin}${route}`, { waitUntil: 'domcontentloaded' });
    await page.waitForLoadState('networkidle', { timeout: 6_000 }).catch(() => {});
  }
}

async function visibleSpinnerCount(page: Page): Promise<number> {
  return await page.locator('main .animate-spin').evaluateAll((els) =>
    els.filter((el) => {
      const rect = el.getBoundingClientRect();
      return rect.width > 0 && rect.height > 0;
    }).length,
  );
}

async function waitUntilNoSpinners(page: Page, timeoutMs = 15_000): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if ((await visibleSpinnerCount(page)) === 0) return;
    await page.waitForTimeout(250);
  }
}

async function assertCleanPageState(page: Page, diag: PageDiagnostics, label: string): Promise<string[]> {
  const faults: string[] = [];
  const bodyText = await page.locator('body').innerText();

  for (const sentence of FORBIDDEN_LOAD_ERROR_SENTENCES) {
    if (bodyText.includes(sentence)) {
      faults.push(`${label}: unexpected load-error sentence visible: ${sentence}`);
    }
  }

  const spinners = await visibleSpinnerCount(page);
  if (spinners > 0) {
    faults.push(`${label}: ${spinners} visible spinner(s) still present after 15s`);
  }

  const toastTexts = await page.locator('[data-toast], [role="status"].toast, .toast-container [role="alert"]').evaluateAll((els) =>
    els
      .filter((el) => {
        const rect = el.getBoundingClientRect();
        return rect.width > 0 && rect.height > 0 && Boolean(el.textContent?.trim());
      })
      .map((el) => el.textContent?.trim() ?? ''),
  );
  if (toastTexts.length > 0) {
    faults.push(`${label}: unexpected toast(s): ${toastTexts.join(' | ')}`);
  }

  if (diag.consoleErrors.length > 0) {
    faults.push(`${label}: console.error(${diag.consoleErrors.length}): ${diag.consoleErrors.join(' | ')}`);
  }
  if (diag.pageErrors.length > 0) {
    faults.push(`${label}: pageerror(${diag.pageErrors.length}): ${diag.pageErrors.join(' | ')}`);
  }
  if (diag.httpErrors.length > 0) {
    faults.push(
      `${label}: unexpected HTTP >=400 (${diag.httpErrors.length}): ${diag.httpErrors
        .map((e) => `${e.method} ${e.status} ${e.url}`)
        .join(' | ')}`,
    );
  }
  return faults;
}

async function saveShot(page: Page, dir: string, relName: string): Promise<string> {
  const full = path.join(dir, relName);
  await mkdir(path.dirname(full), { recursive: true });
  await page.screenshot({ path: full, fullPage: true });
  return relName;
}

async function diagnoseEmptyVaultsVisit(options: {
  page: Page;
  origin: string;
  harness: Rc32ManagedHarness;
  diag: ReturnType<typeof attachDiagnostics>;
  outDir: string;
  label: string;
}): Promise<PageReport> {
  const { page, origin, harness, diag, outDir, label } = options;
  diag.reset();
  const tracker = attachRequestTracker(page);
  const shots: string[] = [];
  const seen: string[] = [];
  const faults: string[] = [];
  const extra: Record<string, unknown> = {};

  await navigateSpa(page, origin, '/vaults');
  await expect(page).toHaveURL(/\/vaults(?:[?#]|$)/, { timeout: 10_000 });
  await expect(page.getByRole('heading', { name: en.vaults.title }).first()).toBeVisible({ timeout: 15_000 });
  await waitUntilNoSpinners(page, 15_000);
  await page.waitForLoadState('networkidle', { timeout: 2_500 }).catch(() => {});

  const requests = tracker.stop();
  const openRequests = requests.filter((r) => r.finishedAtMs === null);
  const vaultSecretsRequests = requests.filter((r) => r.url.includes('/api/vault/secrets'));
  extra.request_count = requests.length;
  extra.open_requests = openRequests;
  extra.vault_secrets_requests = vaultSecretsRequests;

  const directProbe = await harness.directProbe('b');
  extra.direct_probe = directProbe;

  const bodyText = await page.locator('body').innerText();
  const hasVaultEmpty =
    bodyText.includes(en.vaults.empty) || bodyText.includes(en.vaults.envImport.emptyTitle);
  const spinnersAfter15s = await visibleSpinnerCount(page);

  if (hasVaultEmpty) {
    seen.push(bodyText.includes(en.vaults.envImport.emptyTitle) ? en.vaults.envImport.emptyTitle : en.vaults.empty);
  } else {
    faults.push(`${label}: neither vaults.empty nor vaults.envImport.emptyTitle appeared`);
  }

  shots.push(await saveShot(page, outDir, `empty/${label}-desktop.png`));

  if (!hasVaultEmpty || spinnersAfter15s > 0) {
    const refreshBtn = page.getByRole('button', { name: en.vaults.refresh });
    let afterRefreshEmpty = false;
    if (await refreshBtn.isVisible().catch(() => false)) {
      await refreshBtn.click();
      await waitUntilNoSpinners(page, 10_000);
      const textAfterRefresh = await page.locator('body').innerText();
      afterRefreshEmpty =
        textAfterRefresh.includes(en.vaults.empty) || textAfterRefresh.includes(en.vaults.envImport.emptyTitle);
      shots.push(await saveShot(page, outDir, `empty/${label}-after-refresh.png`));
    }
    extra.after_refresh_recovered = afterRefreshEmpty;

    await page.reload({ waitUntil: 'domcontentloaded' }).catch((err) => {
      extra.reload_error = String(err);
    });
    await waitUntilNoSpinners(page, 10_000);
    const textAfterReload = await page.locator('body').innerText().catch(() => '');
    extra.after_reload_recovered =
      textAfterReload.includes(en.vaults.empty) || textAfterReload.includes(en.vaults.envImport.emptyTitle);
    shots.push(await saveShot(page, outDir, `empty/${label}-after-reload.png`));
  }

  const snap = diag.snapshot();
  faults.push(...(await assertCleanPageState(page, snap, `empty/${label}`)));

  return {
    page: label,
    route: '/vaults',
    mode: 'empty',
    seen,
    faults,
    proxyDrops: snap.proxyDrops,
    consoleErrors: snap.consoleErrors,
    knownConsoleNotices: snap.knownConsoleNotices,
    pageErrors: snap.pageErrors,
    httpErrors: snap.httpErrors,
    knownHttpErrors: snap.knownHttpErrors,
    screenshots: shots,
    extra,
  };
}

test('rc32 frozen real-service page verification (seeded, empty, 500+retry incl #6684 dialog, negative proof)', async ({ browser }, testInfo) => {
  const engine = testInfo.project.name;
  const outDir = path.join(ARTIFACT_ROOT, engine);
  await mkdir(outDir, { recursive: true });

  const harness = new Rc32ManagedHarness();
  const reports: PageReport[] = [];
  const allFaults: string[] = [];

  try {
    const info = await harness.start();
    await harness.setIdpMode('normal', true);
    const seed = info.seed_meta;
    const originA = info.instances.a.origin;
    const originB = info.instances.b.origin;

    const seededCases: Array<{
      name: string;
      route: string;
      expected: string[];
    }> = [
      { name: 'logs', route: '/settings/diagnostics/logs', expected: [seed.logs[0], seed.logs[1]] },
      { name: 'users', route: '/settings/platforms/users', expected: [...seed.users, ...(seed.bind_code ? [seed.bind_code] : [])] },
      { name: 'channels', route: '/settings/platforms/groups', expected: seed.channels },
      { name: 'devices', route: '/settings/remote-access', expected: [seed.device_name] },
      { name: 'devices-activity', route: '/settings/remote-access/activity', expected: [en.devices.activity.remoteAccessOn, seed.device_name] },
      { name: 'skills', route: '/skills', expected: [seed.skill_name] },
      { name: 'mcp', route: '/skills?tab=mcp', expected: [seed.mcp_name] },
      { name: 'vaults', route: '/vaults', expected: seed.vault_seeded.length > 0 ? seed.vault_seeded : [en.vaults.title] },
    ];

    // =========================================================================
    // A + B: SEEDED INSTANCE (inst-a.localhost) — Desktop + Phone
    // =========================================================================
    const ctxA = await browser.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP_VIEWPORT });
    const violationsA = await installBrowserLoopbackGuard(ctxA);
    const pageA = await ctxA.newPage();
    const diagA = attachDiagnostics(pageA);

    await signIn(pageA, originA);

    const seededReportsByName = new Map<string, PageReport>();
    for (const item of seededCases) {
      diagA.reset();
      const shots: string[] = [];
      const seen: string[] = [];
      const faults: string[] = [];

      try {
        await navigateSpa(pageA, originA, item.route);
        await waitUntilNoSpinners(pageA, 15_000);
        for (const text of item.expected) {
          await expect(pageA.locator('body')).toContainText(text, { timeout: 15_000 });
        }
        await pageA.waitForLoadState('networkidle', { timeout: 2_500 }).catch(() => {});
        seen.push(...item.expected);
      } catch (err) {
        faults.push(`seeded desktop missing expected text on ${item.name}: ${String(err)}`);
      }

      const desktopDiag = diagA.snapshot();
      faults.push(...(await assertCleanPageState(pageA, desktopDiag, `seeded/${item.name}/desktop`)));
      shots.push(await saveShot(pageA, outDir, `seeded/${item.name}-desktop.png`));

      const rep: PageReport = {
        page: item.name,
        route: item.route,
        mode: 'seeded',
        seen,
        faults,
        proxyDrops: desktopDiag.proxyDrops,
        consoleErrors: desktopDiag.consoleErrors,
        knownConsoleNotices: desktopDiag.knownConsoleNotices,
        pageErrors: desktopDiag.pageErrors,
        httpErrors: desktopDiag.httpErrors,
        knownHttpErrors: desktopDiag.knownHttpErrors,
        screenshots: shots,
      };
      reports.push(rep);
      seededReportsByName.set(item.name, rep);
      allFaults.push(...faults);
    }

    // One single resize to phone width for all phone screenshots (avoids WebKit resize stalls).
    const phonePageA = await ctxA.newPage();
    await phonePageA.setViewportSize(PHONE_VIEWPORT);
    await phonePageA.goto(`${originA}/settings/general`, { waitUntil: 'domcontentloaded' });
    await phonePageA.waitForLoadState('networkidle', { timeout: 4_000 }).catch(() => {});
    for (const item of seededCases) {
      await navigateSpa(phonePageA, originA, item.route);
      await waitUntilNoSpinners(phonePageA, 10_000);
      const rep = seededReportsByName.get(item.name);
      if (rep) rep.screenshots.push(await saveShot(phonePageA, outDir, `seeded/${item.name}-phone.png`));
    }
    await phonePageA.close();

    // =========================================================================
    // D: FAILED READ (HTTP 500 + Retry) on Channels, Users, and #6684 RunAgentDialog
    // =========================================================================
    await pageA.setViewportSize(DESKTOP_VIEWPORT);

    // D1: Channels
    {
      await navigateSpa(pageA, originA, '/settings/general');
      diagA.reset();
      const faults: string[] = [];
      const shots: string[] = [];
      const seen: string[] = [];
      let blockChannels = true;
      const unallow500 = diagA.allowStatus((url, status) => url.includes('/api/telegram/chats') && status === 500);
      const handler = async (route: Parameters<Parameters<Page['route']>[1]>[0]) => {
        if (blockChannels) {
          await route.fulfill({
            status: 500,
            contentType: 'application/json',
            body: JSON.stringify({ ok: false, error: 'smoke injected 500' }),
          });
          return;
        }
        await route.continue();
      };
      await pageA.route('**/api/telegram/chats', handler);
      try {
        await navigateSpa(pageA, originA, '/settings/platforms/groups');
        await expect(pageA.locator('body')).toContainText(en.waits.loadErrorInitial, { timeout: 15_000 });
        await expect(pageA.getByRole('button', { name: en.common.retry })).toBeVisible({ timeout: 10_000 });
        const bodyBefore = await pageA.locator('body').innerText();
        if (
          bodyBefore.includes(en.channelList.telegramDiscoveryEmptyTitle)
          || bodyBefore.includes(en.channelList.noChannelsLoaded)
        ) {
          faults.push('channels-500: empty state shown during 500 failure');
        }
        seen.push(`500:${en.waits.loadErrorInitial}`);
        shots.push(await saveShot(pageA, outDir, 'failed-retry/channels-500.png'));

        blockChannels = false;
        await pageA.unroute('**/api/telegram/chats', handler);
        await pageA.getByRole('button', { name: en.common.retry }).click();
        for (const ch of seed.channels) {
          await expect(pageA.locator('body')).toContainText(ch, { timeout: 15_000 });
          seen.push(`retry:${ch}`);
        }
        await pageA.waitForLoadState('networkidle', { timeout: 2_500 }).catch(() => {});
        shots.push(await saveShot(pageA, outDir, 'failed-retry/channels-recovered.png'));
      } catch (err) {
        faults.push(`channels-500-retry failed: ${String(err)}`);
        shots.push(await saveShot(pageA, outDir, 'failed-retry/channels-error.png'));
      } finally {
        await pageA.unroute('**/api/telegram/chats', handler).catch(() => {});
        unallow500();
      }
      const snap = diagA.snapshot();
      if (snap.httpErrors.length > 0) {
        faults.push(`channels-500-retry unexpected HTTP errors: ${JSON.stringify(snap.httpErrors)}`);
      }
      reports.push({
        page: 'channels',
        route: '/settings/platforms/groups',
        mode: 'failed-retry',
        seen,
        faults,
        proxyDrops: snap.proxyDrops,
        consoleErrors: snap.consoleErrors,
        knownConsoleNotices: snap.knownConsoleNotices,
        pageErrors: snap.pageErrors,
        httpErrors: snap.httpErrors,
        knownHttpErrors: snap.knownHttpErrors,
        screenshots: shots,
      });
      allFaults.push(...faults);
    }

    // D2: Users
    {
      await navigateSpa(pageA, originA, '/settings/general');
      diagA.reset();
      const faults: string[] = [];
      const shots: string[] = [];
      const seen: string[] = [];
      let blockUsers = true;
      const unallow500 = diagA.allowStatus((url, status) => url.includes('/api/users') && status === 500);
      const handler = async (route: Parameters<Parameters<Page['route']>[1]>[0]) => {
        if (blockUsers && route.request().method() === 'GET') {
          await route.fulfill({
            status: 500,
            contentType: 'application/json',
            body: JSON.stringify({ ok: false, error: 'smoke injected 500' }),
          });
          return;
        }
        await route.continue();
      };
      await pageA.route('**/api/users**', handler);
      try {
        await navigateSpa(pageA, originA, '/settings/platforms/users');
        await expect(pageA.locator('body')).toContainText(en.waits.loadErrorInitial, { timeout: 15_000 });
        await expect(pageA.getByRole('button', { name: en.common.retry })).toBeVisible({ timeout: 10_000 });
        const bodyBefore = await pageA.locator('body').innerText();
        if (bodyBefore.includes(en.userList.noUsers)) {
          faults.push('users-500: empty state shown during 500 failure');
        }
        seen.push(`500:${en.waits.loadErrorInitial}`);
        shots.push(await saveShot(pageA, outDir, 'failed-retry/users-500.png'));

        blockUsers = false;
        await pageA.unroute('**/api/users**', handler);
        await pageA.getByRole('button', { name: en.common.retry }).click();
        for (const u of seed.users) {
          await expect(pageA.locator('body')).toContainText(u, { timeout: 15_000 });
          seen.push(`retry:${u}`);
        }
        await pageA.waitForLoadState('networkidle', { timeout: 2_500 }).catch(() => {});
        shots.push(await saveShot(pageA, outDir, 'failed-retry/users-recovered.png'));
      } catch (err) {
        faults.push(`users-500-retry failed: ${String(err)}`);
        shots.push(await saveShot(pageA, outDir, 'failed-retry/users-error.png'));
      } finally {
        await pageA.unroute('**/api/users**', handler).catch(() => {});
        unallow500();
      }
      const snap = diagA.snapshot();
      if (snap.httpErrors.length > 0) {
        faults.push(`users-500-retry unexpected HTTP errors: ${JSON.stringify(snap.httpErrors)}`);
      }
      reports.push({
        page: 'users',
        route: '/settings/platforms/users',
        mode: 'failed-retry',
        seen,
        faults,
        proxyDrops: snap.proxyDrops,
        consoleErrors: snap.consoleErrors,
        knownConsoleNotices: snap.knownConsoleNotices,
        pageErrors: snap.pageErrors,
        httpErrors: snap.httpErrors,
        knownHttpErrors: snap.knownHttpErrors,
        screenshots: shots,
      });
      allFaults.push(...faults);
    }

    // D3 (#6684): CreateViaChatDialog on /harness (GET /api/projects -> 500, sentence + Retry, then "Smoke Workspace")
    {
      await navigateSpa(pageA, originA, '/harness');
      await waitUntilNoSpinners(pageA, 15_000);
      const createBtn = pageA.getByRole('button', { name: en.harness.create, exact: true }).first();
      await expect(createBtn).toBeVisible({ timeout: 15_000 });

      diagA.reset();
      const faults: string[] = [];
      const shots: string[] = [];
      const seen: string[] = [];
      let blockProjects = true;
      const unallow500 = diagA.allowStatus((url, status) => url.includes('/api/projects') && status === 500);
      const handler = async (route: Parameters<Parameters<Page['route']>[1]>[0]) => {
        if (blockProjects && route.request().method() === 'GET') {
          await route.fulfill({
            status: 500,
            contentType: 'application/json',
            body: JSON.stringify({ detail: 'smoke injected 500 projects' }),
          });
          return;
        }
        await route.continue();
      };
      await pageA.route('**/api/projects**', handler);
      try {
        await createBtn.click();
        const dialog = pageA.getByRole('dialog');
        await expect(dialog).toBeVisible({ timeout: 10_000 });
        await expect(dialog).toContainText(en.waits.loadErrorInitial, { timeout: 15_000 });
        const retryBtn = dialog.getByRole('button', { name: en.common.retry });
        await expect(retryBtn).toBeVisible({ timeout: 10_000 });
        const dialogText = await dialog.innerText();
        if (dialogText.includes(en.harness.createDialog.noProject)) {
          faults.push('create-via-chat-dialog-500: noProject empty state shown during 500 failure');
        }
        if (dialogText.includes(en.common.loading)) {
          faults.push('create-via-chat-dialog-500: loading text still shown after 500 failure');
        }
        seen.push(`500:${en.waits.loadErrorInitial}`);
        shots.push(await saveShot(pageA, outDir, 'failed-retry/create-via-chat-dialog-500.png'));

        blockProjects = false;
        await pageA.unroute('**/api/projects**', handler);
        await retryBtn.click();
        await expect(dialog).toContainText('Smoke Workspace', { timeout: 15_000 });
        seen.push('retry:Smoke Workspace');
        shots.push(await saveShot(pageA, outDir, 'failed-retry/create-via-chat-dialog-recovered.png'));
      } catch (err) {
        faults.push(`create-via-chat-dialog-500-retry failed: ${String(err)}`);
        shots.push(await saveShot(pageA, outDir, 'failed-retry/create-via-chat-dialog-error.png'));
      } finally {
        await pageA.unroute('**/api/projects**', handler).catch(() => {});
        unallow500();
      }
      const snap = diagA.snapshot();
      if (snap.httpErrors.length > 0) {
        faults.push(`create-via-chat-dialog-500-retry unexpected HTTP errors: ${JSON.stringify(snap.httpErrors)}`);
      }
      reports.push({
        page: 'create-via-chat-dialog',
        route: '/harness',
        mode: 'failed-retry',
        seen,
        faults,
        proxyDrops: snap.proxyDrops,
        consoleErrors: snap.consoleErrors,
        knownConsoleNotices: snap.knownConsoleNotices,
        pageErrors: snap.pageErrors,
        httpErrors: snap.httpErrors,
        knownHttpErrors: snap.knownHttpErrors,
        screenshots: shots,
      });
      allFaults.push(...faults);
    }

    await ctxA.close();

    // =========================================================================
    // C: EMPTY SERVICE (inst-b.localhost) — /vaults FIRST -> other 6 -> /vaults AGAIN
    // =========================================================================
    const ctxB = await browser.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP_VIEWPORT });
    const violationsB = await installBrowserLoopbackGuard(ctxB);
    const pageB = await ctxB.newPage();
    const diagB = attachDiagnostics(pageB);

    await signIn(pageB, originB);

    const vaultsFirstReport = await diagnoseEmptyVaultsVisit({
      page: pageB,
      origin: originB,
      harness,
      diag: diagB,
      outDir,
      label: 'vaults-first',
    });
    reports.push(vaultsFirstReport);
    allFaults.push(...vaultsFirstReport.faults);

    const otherEmptyCases: Array<{
      name: string;
      route: string;
      check: (p: Page) => Promise<string[]>;
    }> = [
      {
        name: 'logs',
        route: '/settings/diagnostics/logs',
        check: async (p) => {
          await harness.clearLogs('b');
          const mainLogBtn = p.getByRole('button', { name: /Main service log/i }).first();
          await mainLogBtn.waitFor({ state: 'visible', timeout: 10_000 });
          await mainLogBtn.click();
          await waitUntilNoSpinners(p, 10_000);
          await expect(p.locator('body')).toContainText(en.logs.noLogsAvailable, { timeout: 10_000 });
          return [en.logs.noLogsAvailable];
        },
      },
      {
        name: 'users',
        route: '/settings/platforms/users',
        check: async (p) => {
          await expect(p.locator('body')).toContainText(en.userList.noUsers, { timeout: 10_000 });
          return [en.userList.noUsers];
        },
      },
      {
        name: 'channels',
        route: '/settings/platforms/groups',
        check: async (p) => {
          await expect(p.locator('body')).toContainText(en.channelList.noChannelsLoaded, { timeout: 10_000 });
          const seenHere = [en.channelList.noChannelsLoaded];
          const tgTab = p.getByRole('button', { name: /Telegram/i }).first();
          await tgTab.waitFor({ state: 'visible', timeout: 10_000 });
          await tgTab.click();
          await waitUntilNoSpinners(p, 10_000);
          await expect(p.locator('body')).toContainText(en.channelList.telegramDiscoveryTitle, { timeout: 10_000 });
          await expect(p.locator('body')).toContainText(en.channelList.noChannelsLoaded, { timeout: 10_000 });
          seenHere.push(en.channelList.telegramDiscoveryTitle);
          return seenHere;
        },
      },
      {
        name: 'devices',
        route: '/settings/remote-access',
        check: async (p) => {
          await expect(p.locator('body')).toContainText(en.devices.title, { timeout: 10_000 });
          return [en.devices.title];
        },
      },
      {
        name: 'devices-activity',
        route: '/settings/remote-access/activity',
        check: async (p) => {
          await expect(p.locator('body')).toContainText(en.devices.activity.title, { timeout: 10_000 });
          return [en.devices.activity.title];
        },
      },
      {
        name: 'skills',
        route: '/skills',
        check: async (p) => {
          await expect(p.locator('body')).toContainText(en.skills.empty, { timeout: 10_000 });
          return [en.skills.empty];
        },
      },
      {
        name: 'mcp',
        route: '/skills?tab=mcp',
        check: async (p) => {
          await expect(p.locator('body')).toContainText(en.mcpHub.empty, { timeout: 10_000 });
          return [en.mcpHub.empty];
        },
      },
    ];

    for (const item of otherEmptyCases) {
      if (item.name === 'logs') {
        await harness.clearLogs('b');
      }
      diagB.reset();
      const shots: string[] = [];
      const seen: string[] = [];
      const faults: string[] = [];

      await navigateSpa(pageB, originB, item.route);
      await waitUntilNoSpinners(pageB, 15_000);
      try {
        seen.push(...(await item.check(pageB)));
      } catch (err) {
        faults.push(`empty/${item.name}: ${String(err)}`);
      }
      await pageB.waitForLoadState('networkidle', { timeout: 2_500 }).catch(() => {});

      const emptyDiag = diagB.snapshot();
      faults.push(...(await assertCleanPageState(pageB, emptyDiag, `empty/${item.name}`)));
      shots.push(await saveShot(pageB, outDir, `empty/${item.name}-desktop.png`));

      reports.push({
        page: item.name,
        route: item.route,
        mode: 'empty',
        seen,
        faults,
        proxyDrops: emptyDiag.proxyDrops,
        consoleErrors: emptyDiag.consoleErrors,
        knownConsoleNotices: emptyDiag.knownConsoleNotices,
        pageErrors: emptyDiag.pageErrors,
        httpErrors: emptyDiag.httpErrors,
        knownHttpErrors: emptyDiag.knownHttpErrors,
        screenshots: shots,
      });
      allFaults.push(...faults);
    }

    const vaultsAfterAllReport = await diagnoseEmptyVaultsVisit({
      page: pageB,
      origin: originB,
      harness,
      diag: diagB,
      outDir,
      label: 'vaults-after-all',
    });
    reports.push(vaultsAfterAllReport);
    allFaults.push(...vaultsAfterAllReport.faults);

    // =========================================================================
    // E: NEGATIVE PROOF — running B's seeded assertions on unseeded inst-b MUST go red
    // =========================================================================
    const negativeTargets = seededCases.filter((c) =>
      ['logs', 'users', 'channels', 'devices', 'skills', 'mcp', 'vaults'].includes(c.name)
      && (c.name !== 'vaults' || seed.vault_seeded.length > 0),
    );
    for (const item of negativeTargets) {
      let wentRed = false;
      let reason = '';
      try {
        await navigateSpa(pageB, originB, item.route);
        await waitUntilNoSpinners(pageB, 10_000);
        for (const text of item.expected) {
          await expect(pageB.locator('body')).toContainText(text, { timeout: 2_000 });
        }
      } catch (err) {
        wentRed = true;
        reason = String(err).split('\n')[0];
      }
      const faults = wentRed ? [] : [`negative-proof/${item.name}: seeded assertion unexpectedly PASSED on empty instance`];
      reports.push({
        page: item.name,
        route: item.route,
        mode: 'negative-proof',
        seen: wentRed ? [`red-as-expected: ${reason}`] : ['UNEXPECTED_PASS'],
        faults,
        proxyDrops: [],
        consoleErrors: [],
        knownConsoleNotices: [],
        pageErrors: [],
        httpErrors: [],
        knownHttpErrors: [],
        screenshots: [],
      });
      allFaults.push(...faults);
    }

    await ctxB.close();

    const egress = await assertZeroLoopbackViolations(
      harness as unknown as Parameters<typeof assertZeroLoopbackViolations>[0],
      [...violationsA, ...violationsB],
    );

    const totalProxyDrops = reports.reduce((sum, r) => sum + r.proxyDrops.length, 0);
    const summary = {
      engine,
      seed_meta: seed,
      egress,
      total_faults: allFaults.length,
      total_proxy_drops: totalProxyDrops,
      faults: allFaults,
      reports,
    };
    await writeFile(path.join(outDir, 'report.json'), JSON.stringify(summary, null, 2), 'utf8');
    console.log(`RC32_PAGES_SUMMARY engine=${engine} faults=${allFaults.length} proxyDrops=${totalProxyDrops}`);
    for (const r of reports) {
      console.log(
        `  [${r.mode}] ${r.page}: seen=${JSON.stringify(r.seen)} faults=${r.faults.length} proxyDrops=${r.proxyDrops.length} http4xx5xx=${r.httpErrors.length} known403=${r.knownHttpErrors.length} consoleErr=${r.consoleErrors.length}`,
      );
      if (r.extra && (r.page === 'vaults-first' || r.page === 'vaults-after-all')) {
        console.log(`    VAULT_DIAG ${r.page}: ${JSON.stringify({
          request_count: r.extra.request_count,
          open_requests: r.extra.open_requests,
          vault_secrets_requests: r.extra.vault_secrets_requests,
          direct_probe: r.extra.direct_probe,
        })}`);
      }
      for (const f of r.faults) console.log(`    FAULT: ${f}`);
    }

    expect(allFaults, `rc32 real-service page faults on ${engine}:\n${allFaults.join('\n')}`).toEqual([]);
  } finally {
    await harness.stop();
  }
});
