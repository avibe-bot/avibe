/**
 * Shared client utilities for rc34 Row 7 real-service Playwright specs (Points 1-6).
 */

import { spawn, type ChildProcess } from 'node:child_process';
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { type Locator, type Page } from '@playwright/test';
import {
  approveSyntheticIdpLogin,
  type HarnessInfo,
} from './harnessClient';

export const REPO_ROOT = path.resolve(process.cwd(), '..');
export const RC34_HARNESS_SCRIPT = path.join(REPO_ROOT, 'tests', 'e2e', 'drivers', 'rc34_row7_harness.py');

export const DESKTOP = { width: 1280, height: 800 };
export const PHONE = { width: 390, height: 844 };

export type Row7Info<T = Record<string, unknown>> = HarnessInfo & { seed_meta: T };

export type PageIssueLog = {
  consoleErrors: string[];
  proxyDrops: string[];
  pageErrors: string[];
  knownViewTransitionAborts?: string[];
  httpErrors: Array<{ url: string; status: number; method: string; code?: string }>;
  draftConflict409s?: Array<{ url: string; code: string }>;
  retries?: number;
};

export function isProxyDropMessage(text: string): boolean {
  return (
    text.includes('net::ERR_TOO_MANY_RETRIES')
    || text.includes('TypeError: Load failed')
    || text.includes('due to access control checks')
    || text.includes('Unable to preload CSS')
    || text.includes('Importing a module script failed')
    || text.includes('ResizeObserver loop completed with undelivered notifications')
  );
}

export function pointOutDir(engine: string, point: string): string {
  return path.resolve(process.cwd(), 'e2e/.artifacts/rc34-row7-reports', engine, point);
}

export class Rc34Row7ManagedHarness<T = Record<string, unknown>> {
  private child: ChildProcess | null = null;
  private tempDir: string | null = null;
  private stderrChunks: string[] = [];
  info!: Row7Info<T>;

  async start(profile: 'general' | 'waits' | 'inbox3' | 'partner_topics' | 'partner_topics_off' | 'quoting'): Promise<Row7Info<T>> {
    this.tempDir = await mkdtemp(path.join(tmpdir(), `avibe-rc34-${profile}-`));
    const readyFile = path.join(this.tempDir, 'ready.json');
    const python = process.env.AVIBE_SMOKE_PYTHON || 'python3';
    const child = spawn(
      python,
      [RC34_HARNESS_SCRIPT, '--host-a', 'inst-a.localhost', '--profile', profile, '--ready-file', readyFile],
      {
        cwd: REPO_ROOT,
        stdio: ['ignore', 'ignore', 'pipe'],
        env: { ...process.env },
      },
    );
    this.child = child;
    child.stderr?.on('data', (chunk: Buffer) => {
      if (this.stderrChunks.length < 250) this.stderrChunks.push(chunk.toString('utf8'));
    });

    const deadline = Date.now() + 60_000;
    while (Date.now() < deadline) {
      if (child.exitCode !== null) {
        await this.stop();
        throw new Error(`rc34(${profile}) harness exited (${child.exitCode}): ${this.stderrChunks.join('').slice(-2000)}`);
      }
      try {
        const raw = await readFile(readyFile, 'utf8');
        if (raw.trim()) {
          this.info = JSON.parse(raw) as Row7Info<T>;
          await this.controlPost('/__control/idp-mode', { mode: 'normal', consent_ui: true });
          return this.info;
        }
      } catch {
        // waiting
      }
      await new Promise((r) => setTimeout(r, 200));
    }
    await this.stop();
    throw new Error(`rc34(${profile}) harness timed out: ${this.stderrChunks.join('').slice(-2000)}`);
  }

  async controlPost<R = Record<string, unknown>>(route: string, body: Record<string, unknown>): Promise<R> {
    const res = await fetch(`${this.info.control_url}${route}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const text = await res.text();
    if (!res.ok) throw new Error(`control ${route} failed (${res.status}): ${text}`);
    return JSON.parse(text) as R;
  }

  async egressAudit(): Promise<{ entries: unknown[]; count: number }> {
    const res = await fetch(`${this.info.control_url}/__control/egress-audit`);
    if (!res.ok) throw new Error(`egress-audit failed (${res.status})`);
    return (await res.json()) as { entries: unknown[]; count: number };
  }

  async stop(): Promise<void> {
    if (this.child && this.child.exitCode === null) {
      this.child.kill('SIGTERM');
      await new Promise((r) => setTimeout(r, 500));
    }
    this.child = null;
    if (this.tempDir) {
      await rm(this.tempDir, { recursive: true, force: true }).catch(() => {});
      this.tempDir = null;
    }
  }
}

export function attachIssueTracker(page: Page, log: PageIssueLog): void {
  if (!log.proxyDrops) log.proxyDrops = [];
  if (!log.draftConflict409s) log.draftConflict409s = [];
  let expected404Count = 0;
  let expectedDraft409Count = 0;
  page.on('console', (msg) => {
    if (msg.type() !== 'error') return;
    const text = msg.text();
    if (text.includes('Viewport argument key "interactive-widget"')) return;
    if (expected404Count > 0 && text.includes('status of 404')) {
      expected404Count -= 1;
      return;
    }
    if (expectedDraft409Count > 0 && text.includes('status of 409')) {
      expectedDraft409Count -= 1;
      return;
    }
    if (
      isProxyDropMessage(text) ||
      text.includes('net::ERR_EMPTY_RESPONSE') ||
      text.includes('Connection terminated unexpectedly')
    ) {
      log.proxyDrops.push(text);
      return;
    }
    log.consoleErrors.push(text);
  });
  page.on('pageerror', (err) => {
    const text = String(err);
    if (isProxyDropMessage(text)) {
      log.proxyDrops.push(`pageerror: ${text}`);
      return;
    }
    // On rc35, navigationMotion.ts absorbs skipped ViewTransition AbortErrors; any remaining one is a real pageError.
    log.pageErrors.push(text);
  });
  page.on('response', async (res) => {
    const status = res.status();
    const url = res.url();
    const method = res.request().method();
    if (status === 404 && (url.includes('/api/show-pages/') || url.includes('/browser-handovers') || url.includes('/api/topic-list/row/'))) {
      expected404Count += 1;
      return;
    }
    if (status === 409 && method === 'PUT' && url.includes('/draft')) {
      let code: string | undefined;
      try {
        const body = (await res.json()) as { code?: string };
        code = body?.code;
      } catch {
        code = undefined;
      }
      if (code === 'draft_conflict') {
        log.draftConflict409s!.push({ url, code });
        const idx = log.consoleErrors.findIndex((c) => c.includes('status of 409'));
        if (idx >= 0) {
          log.consoleErrors.splice(idx, 1);
        } else {
          expectedDraft409Count += 1;
        }
        return;
      }
      log.httpErrors.push({ url, status, method, code });
      return;
    }
    if (status >= 400) {
      log.httpErrors.push({ url, status, method });
    }
  });
}

export async function waitVisible(locator: Locator, timeoutMs = 10_000): Promise<boolean> {
  try {
    await locator.waitFor({ state: 'visible', timeout: timeoutMs });
    return true;
  } catch {
    return false;
  }
}

export async function livenessProbe(page: Page, label: string, timeoutMs = 3_000): Promise<'ok' | 'HUNG_3S'> {
  const started = Date.now();
  const res = await Promise.race([
    page.evaluate(() => 1).then(() => 'ok' as const),
    new Promise<'HUNG_3S'>((resolve) => setTimeout(() => resolve('HUNG_3S'), timeoutMs)),
  ]);
  console.log(`[LIVENESS] ${label}: ${res} (${Date.now() - started}ms)`);
  return res;
}

export async function signInPage(page: Page, origin: string): Promise<void> {
  await gotoWithRetry(page, `${origin}/auth/login`);
  await approveSyntheticIdpLogin(page, origin);
  await page.waitForURL((u) => u.origin === origin && !u.pathname.startsWith('/auth/'), { timeout: 15_000 }).catch(() => {});
  await page.waitForLoadState('networkidle', { timeout: 5_000 }).catch(() => {});
  await page.waitForTimeout(300);
}

export async function gotoWithRetry(
  page: Page,
  url: string,
  timeoutMs = 25_000,
  issues?: PageIssueLog,
): Promise<void> {
  for (let attempt = 0; attempt < 3; attempt += 1) {
    try {
      await page.goto(url, { waitUntil: 'domcontentloaded', timeout: timeoutMs });
      return;
    } catch (err) {
      if (attempt === 2) throw err;
      if (issues) issues.retries = (issues.retries ?? 0) + 1;
      console.log(`[RETRY goto attempt=${attempt + 1}] ${url}: ${String(err).slice(0, 120)}`);
      await page.waitForTimeout(500);
    }
  }
}

export async function reloadWithRetry(
  page: Page,
  timeoutMs = 25_000,
  issues?: PageIssueLog,
): Promise<void> {
  for (let attempt = 0; attempt < 3; attempt += 1) {
    try {
      await page.reload({ waitUntil: 'domcontentloaded', timeout: timeoutMs });
      return;
    } catch (err) {
      if (attempt === 2) throw err;
      if (issues) issues.retries = (issues.retries ?? 0) + 1;
      console.log(`[RETRY reload attempt=${attempt + 1}] ${page.url()}: ${String(err).slice(0, 120)}`);
      await page.waitForTimeout(500);
    }
  }
}

export async function setUiLanguage(
  page: Page,
  lang: 'en' | 'zh',
  harnessOrOrigin?: Rc34Row7ManagedHarness<unknown> | string,
): Promise<void> {
  // Never run fetch() inside page.evaluate (WebKit can stall) and never call inst-a.localhost from Node
  // (Linux container Node DNS has no *.localhost wildcard). Use control server on 127.0.0.1 + addInitScript.
  await page.addInitScript((code) => {
    try {
      window.localStorage.setItem('i18nextLng', code);
    } catch {
      // ignore
    }
  }, lang);
  if (harnessOrOrigin && typeof harnessOrOrigin !== 'string') {
    await harnessOrOrigin.controlPost('/__control/set-language', { language: lang });
  }
}

export async function saveShot(page: Page, outDir: string, rel: string, fullPage = false): Promise<string> {
  const full = path.join(outDir, rel);
  await mkdir(path.dirname(full), { recursive: true });
  await page.screenshot({ path: full, fullPage, timeout: 10_000 });
  return rel;
}

export async function writePointReport(outDir: string, point: string, engine: string, payload: Record<string, unknown>): Promise<void> {
  await mkdir(outDir, { recursive: true });
  await writeFile(path.join(outDir, `report-${point}.json`), JSON.stringify({ point, engine, ...payload }, null, 2), 'utf8');
  console.log(`RC34_ROW7_REPORT point=${point} engine=${engine} summary=${JSON.stringify({
    faults: (payload.faults as unknown[] | undefined)?.length ?? 0,
    consoleErrors: (payload.issues as PageIssueLog | undefined)?.consoleErrors.length ?? 0,
    pageErrors: (payload.issues as PageIssueLog | undefined)?.pageErrors.length ?? 0,
    httpErrors: (payload.issues as PageIssueLog | undefined)?.httpErrors.length ?? 0,
    egress: payload.egress,
  })}`);
}
