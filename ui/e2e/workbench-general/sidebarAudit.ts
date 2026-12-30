import { writeFile } from 'node:fs/promises';

import { expect, test, type Page } from '../support/browserTest';

import { ORIGIN, serveProduct as serveWorkbench, type Lang } from './support';

// Keep failure evidence as well as passing guards: these cases must never
// accept the support harness's generic unknown-API fallback as an empty result.
const audits = new WeakMap<Page, { denied: string[]; unknown: string[]; pageErrors: string[]; reads: string[] }>();

export async function serveSidebarProduct(page: Page, lang: Lang = 'en') {
  const pageErrors: string[] = [];
  page.on('pageerror', (error) => pageErrors.push(error.message));
  const denied = await serveWorkbench(page, lang);
  const audit = { denied, unknown: [] as string[], pageErrors, reads: [] as string[] };
  audits.set(page, audit);
  const inheritedReads = new Set([
    '/api/session', '/api/config', '/api/csrf-token', '/api/projects',
    '/api/workbench/projects-bootstrap', '/api/sessions', '/api/agents',
    '/api/inbox', '/api/notifications/preferences', '/api/version', '/api/events', '/api/macos/login-session',
    '/api/desktop/computer-use/status', '/api/bots', '/api/sessions/ses_main',
    // The Owner's home reads the main Bot's conversation through the read that creates it.
    '/api/sessions/main',
    // The home's Getting started and tip, answered by the shared harness.
    '/api/home/preferences', '/api/remote-access/status', '/api/web-push/status',
    // The shell's pending Vault, device schedule, to-do and saved reads, answered empty by the shared harness.
    '/api/vault/requests', '/api/devices/requests/pending', '/api/todos', '/api/keeps',
    // The shell reads credential health for the remote-access paused notice, answered ok by the shared harness.
    '/api/health',
  ]);
  await page.route('**/api/**', (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (request.method() !== 'GET' || new URL(request.url()).origin !== ORIGIN) {
      denied.push(`${request.method()} ${request.url()}`);
      return route.abort();
    }
    audit.reads.push(path);
    if (path === '/api/asr/status') return route.fulfill({ json: { available: false } });
    if (path === '/api/archived-chats') return route.fulfill({ json: { total: 0, rows: [], next: null } });
    if (path === '/api/show-pages') return route.fulfill({ json: { pages: [] } });
    if (path === '/api/dock') return route.fulfill({ json: {
      dock: { order: ['files', 'terminal', 'editor', 'library'], pins: [] },
    } });
    if (path === '/api/macos/login-session') return route.fulfill({ json: { ok: true, state: 'healthy' } });
    // The home composer starts a new Session at the remembered fast-mode default.
    if (path === '/api/workbench/prefs') return route.fulfill({ json: {
      ok: true, background_work_banner_enabled: true, fast_mode_default: false,
    } });
    if (inheritedReads.has(path)) return route.fallback();
    audit.unknown.push(`${request.method()} ${request.url()}`);
    return route.abort();
  });
  return denied;
}

export function registerSidebarAuditAfterEach() {
  test.afterEach(async ({ page }, info) => {
    const audit = audits.get(page);
    expect(audit).toBeDefined();
    const evidence = info.outputPath('traffic-and-page-errors.json');
    await writeFile(evidence, JSON.stringify(audit, null, 2));
    await info.attach('traffic-and-page-errors', { path: evidence, contentType: 'application/json' });
    expect(audit!.denied).toEqual([]);
    expect(audit!.unknown).toEqual([]);
    expect(audit!.pageErrors).toEqual([]);
  });
}
