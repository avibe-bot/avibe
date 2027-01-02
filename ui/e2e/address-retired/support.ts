// Shared local replay harness for retired-address browser specs
// (docs/plans/instance-address-change.md E2, E3). The responses are the
// instance's own bytes (cleaning-response.json, written by write_fixture.py and
// pinned by tests/test_instance_address.py).
import { expect, test, type Page } from '@playwright/test';
import { readFileSync } from 'node:fs';
import http from 'node:http';
import type { AddressInfo } from 'node:net';
import { fileURLToPath } from 'node:url';

export type Fixed = { status: number; headers: [string, string][]; body: string };
export type FirstVisitFixture = {
  clear_site_data: string;
  marker_cookie: string;
  marker_cookie_max_age: number;
  unregister_worker: string;
};
export const fixture = JSON.parse(
  readFileSync(fileURLToPath(new URL('./cleaning-response.json', import.meta.url)), 'utf8'),
) as { receipt: string; document: Fixed; worker: Fixed; report: Fixed; first_visit_clear: FirstVisitFixture };

export type Mode = 'live' | 'retired' | 'script-only' | 'header-only' | 'worker-only' | 'probe';

const SEED_PAGE = `<!doctype html><title>seed</title><script>
(async () => {
  localStorage.setItem('avibe.session-drafts.v1', 'unsent text');
  sessionStorage.setItem('scroll', '10');
  for (const name of ['avibe-local-store', 'avibe-local-snapshots', 'another-store']) {
    await new Promise((resolve, reject) => {
      const request = indexedDB.open(name, 1);
      request.onupgradeneeded = () => request.result.createObjectStore('rows');
      request.onsuccess = () => {
        const db = request.result;
        const tx = db.transaction('rows', 'readwrite');
        tx.objectStore('rows').put({ text: 'private' }, 'k');
        tx.oncomplete = () => { db.close(); resolve(); };
      };
      request.onerror = () => reject(request.error);
    });
  }
  // An authenticated response the app lets the browser keep for a year.
  await (await fetch('/private-cached')).text();
  const cache = await caches.open('avibe-web-push-endpoints');
  await cache.put('/cached', new Response('private'));
  await navigator.serviceWorker.register('/push-sw.js');
  await navigator.serviceWorker.ready;
  document.cookie = 'script_cookie=1; Path=/';
  window.__seeded = true;
})();
</script>`;

function send(res: http.ServerResponse, fixed: Fixed, options: { dropClearing?: boolean; body?: string } = {}): void {
  const headers: Record<string, string | string[]> = {};
  for (const [key, value] of fixed.headers) {
    if (options.dropClearing && key === 'clear-site-data') continue;
    const held = headers[key];
    headers[key] = held === undefined ? value : [...(Array.isArray(held) ? held : [held]), value];
  }
  res.writeHead(fixed.status, headers);
  res.end(options.body ?? fixed.body);
}

function plain(res: http.ServerResponse, type: string, body: string): void {
  res.writeHead(200, { 'content-type': type, 'cache-control': 'no-store' });
  res.end(body);
}

export const EMPTY = { databases: [], caches: [], workers: 0 };
// A cleaning page's script leaves only the counters that stop a tab of the old
// app, still open elsewhere, from writing its data back, and the marker that
// tells such a tab to clear itself too.
export const FENCE = [
  'avibe.address-retired.v1',
  'avibe.boot-session.generation.v1',
  'avibe.local-store.epoch.v1',
  'avibe.sign-out-generation.v1',
];

export function expectOnlyTheFence(local: string[], browserName: string): void {
  expect(local).not.toContain('avibe.session-drafts.v1');
  expect(local.filter((key) => !FENCE.includes(key))).toEqual([]);
  // Playwright's WebKit ends the cleaning page as soon as its script has run
  // (the report, the script's last step, still arrives), and what that page
  // wrote last is not always seen by the next one. Chromium shows the fence.
  if (browserName === 'chromium') expect(local).toEqual(FENCE);
}

export async function held(page: Page) {
  return page.evaluate(async () => ({
    local: Object.keys(localStorage).sort(),
    databases: (await indexedDB.databases()).map((entry) => entry.name ?? '').sort(),
    caches: await caches.keys(),
    workers: (await navigator.serviceWorker.getRegistrations()).length,
    cookie: document.cookie,
  }));
}

export function createRetiredAddressHarness() {
  let mode: Mode = 'live';
  let reports: string[] = [];
  /** Times the server itself answered the long-cached private response. */
  let privateHits = 0;
  let server: http.Server;
  let origin = '';

  test.beforeAll(async () => {
    server = http.createServer((req, res) => {
      const path = (req.url ?? '/').split('?')[0];
      if (path === '/private-cached' && (mode === 'live' || mode === 'probe')) {
        privateHits += 1;
        res.writeHead(200, { 'content-type': 'text/plain', 'cache-control': 'private, max-age=31536000, immutable' });
        res.end('private bytes');
        return;
      }
      if (mode === 'live') {
        if (path === '/push-sw.js') plain(res, 'text/javascript', "self.addEventListener('push', () => {});");
        else plain(res, 'text/html', SEED_PAGE);
        return;
      }
      if (mode === 'probe') {
        plain(res, 'text/html', '<!doctype html><title>probe</title>');
        return;
      }
      if (mode === 'worker-only') {
        // No page clears anything here: only the replacement worker acts.
        if (path === '/push-sw.js') send(res, fixture.worker, { dropClearing: true });
        else plain(res, 'text/html', '<!doctype html><title>idle</title>');
        return;
      }
      if (req.method === 'POST' && path === '/__avibe/address-cleared') {
        let body = '';
        req.on('data', (chunk) => { body += chunk; });
        req.on('end', () => {
          reports.push(body);
          send(res, fixture.report);
        });
        return;
      }
      if (path === '/push-sw.js') {
        send(res, fixture.worker, { dropClearing: mode === 'script-only' });
        return;
      }
      send(res, fixture.document, {
        dropClearing: mode === 'script-only',
        body: mode === 'header-only' ? '<!doctype html><title>moved</title>' : undefined,
      });
    });
    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
    // ``localhost`` is a secure context, which storage clearing and workers need.
    origin = `http://localhost:${(server.address() as AddressInfo).port}`;
  });

  test.afterAll(async () => {
    await new Promise((resolve) => server.close(resolve));
  });

  test.beforeEach(async ({ context, page }) => {
    // The repository's browser isolation: no real clipboard, no window focus, no native bridge.
    const isolation = '../../scripts/safe-browser.mjs';
    const { installBrowserIsolation } = await import(isolation) as {
      installBrowserIsolation: (target: typeof context) => Promise<void>;
    };
    await installBrowserIsolation(context);
    mode = 'live';
    reports = [];
    privateHits = 0;
    await page.goto(`${origin}/sessions/abc`);
    await page.waitForFunction(() => (window as unknown as { __seeded?: boolean }).__seeded === true);
    expect((await held(page)).databases).toEqual(['another-store', 'avibe-local-snapshots', 'avibe-local-store']);
  });

  /** Whether the browser still answers the private response from its HTTP cache. */
  async function servesPrivateFromCache(page: Page): Promise<boolean> {
    mode = 'probe';
    const fresh = await page.context().newPage();
    try {
      await fresh.goto(`${origin}/`);
      const before = privateHits;
      await fresh.evaluate(async () => (await fetch('/private-cached')).text());
      return privateHits === before;
    } finally {
      await fresh.close();
    }
  }

  /** What the origin still holds, read from a fresh page of the same browser profile. */
  async function probe(page: Page) {
    mode = 'probe';
    const fresh = await page.context().newPage();
    try {
      await fresh.goto(`${origin}/`);
      return await held(fresh);
    } finally {
      await fresh.close();
    }
  }

  return {
    get origin() { return origin; },
    get reports() { return reports; },
    setMode(next: Mode) { mode = next; },
    servesPrivateFromCache,
    probe,
  };
}
