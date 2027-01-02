// Cross-engine (Chromium + WebKit) real-browser proof of one-time first-visit
// origin clearing on an active managed address (S6 / point g).
// Exercises:
// - Control (switch off) vs Treatment (switch on) with Home A's Show Page SW,
//   storage, HTTP cache, and planted cookies (vibe_csrf_token, former_planted);
// - Explicit Chromium vs WebKit behavior: Chromium honors Clear-Site-Data
//   synchronously for storage/cache/SW; WebKit expires foreign cookies and
//   evicts the missing Show Page SW via the narrowed second belt;
// - Existing signed-in Home B browser holding a draft: draft, session, and
//   cookies untouched, marker stamped, zero Clear-Site-Data headers;
// - Cleared browser signing in first try via ordinary OAuth AND via
//   /new-device#<secret> mail link (fragment survives clearing);
// - Browser refusing the marker cookie: harmless re-clear until signed in;
// - Narrowed second belt evicts missing former Show Page SW while preserving
//   Home B's real Show Page SW.
import { expect, test, type Page } from '@playwright/test';
import http from 'node:http';
import type { AddressInfo } from 'node:net';
import { fixture } from './support';

const FVC = fixture.first_visit_clear;
const MARKER_COOKIE_LOCAL = 'avibe_origin_local'; // HTTP localhost stands in for __Host-avibe_origin
const HOME_A_MARKER = 'v1.home-a-former-holder';
const HOME_B_MARKER = 'v1.home-b-present-holder';
const HOME_B_SESSION = 'home-b-session-valid';

type Phase = 'home-a' | 'home-b-off' | 'home-b-on';

function parseCookies(header: string | undefined): Record<string, string> {
  const out: Record<string, string> = {};
  if (!header) return out;
  for (const part of header.split(';')) {
    const idx = part.indexOf('=');
    if (idx <= 0) continue;
    const key = part.slice(0, idx).trim();
    const val = part.slice(idx + 1).trim();
    if (key && !(key in out)) out[key] = val;
  }
  return out;
}

function expireRequestCookies(rawPath: string, cookies: Record<string, string>, protectedNames: Set<string>): string[] {
  const prefixes = ['/'];
  let cur = '';
  for (const seg of rawPath.split('/').filter(Boolean)) {
    cur += `/${seg}`;
    prefixes.push(cur, `${cur}/`);
  }
  const expired: string[] = [];
  const fixed = ['vibe_csrf_token', 'vibe_session_local', 'vibe_oauth_state', ...Object.keys(cookies)];
  const seen = new Set<string>();
  for (const p of prefixes) {
    for (const name of fixed) {
      if (protectedNames.has(name)) continue;
      const key = `${name}\0${p}`;
      if (seen.has(key)) continue;
      seen.add(key);
      expired.push(`${name}=; Path=${p}; Max-Age=0; Expires=Thu, 01 Jan 1970 00:00:00 GMT`);
    }
  }
  return expired;
}

const HOME_A_PAGE = `<!doctype html><title>Home A</title><script>
(async () => {
  localStorage.setItem('avibe.session-drafts.v1', 'former-holder-draft');
  await new Promise((resolve, reject) => {
    const req = indexedDB.open('avibe-local-store', 1);
    req.onupgradeneeded = () => req.result.createObjectStore('rows');
    req.onsuccess = () => {
      const db = req.result;
      const tx = db.transaction('rows', 'readwrite');
      tx.objectStore('rows').put({ text: 'former-holder-idb' }, 'k');
      tx.oncomplete = () => { db.close(); resolve(); };
    };
    req.onerror = () => reject(req.error);
  });
  await (await fetch('/cached-former')).text();
  const cache = await caches.open('home-a-show-cache');
  await cache.put('/p/old-share/data', new Response('former-cache-entry'));
  const reg = await navigator.serviceWorker.register('/p/old-share/sw.js', { scope: '/p/old-share/' });
  if (!reg.active) {
    const sw = reg.installing || reg.waiting;
    if (sw) {
      await new Promise((resolve) => {
        if (sw.state === 'activated') return resolve();
        sw.addEventListener('statechange', () => {
          if (sw.state === 'activated') resolve();
        });
      });
    }
  }
  window.__seededHomeA = true;
})();
</script>`;

const HOME_A_SHOW_SW = `
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (e) => e.waitUntil(self.clients.claim()));
self.addEventListener('fetch', (e) => {
  const url = new URL(e.request.url);
  if (url.pathname === '/p/old-share/' || url.pathname === '/p/old-share/index.html') {
    e.respondWith(new Response('<!doctype html><title>from-home-a</title><div id="who">from-home-a</div>', {
      headers: { 'content-type': 'text/html; charset=utf-8' },
    }));
  }
});
`;

const HOME_B_REAL_SHOW_SW = `
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (e) => e.waitUntil(self.clients.claim()));
self.addEventListener('fetch', (e) => {
  const url = new URL(e.request.url);
  if (url.pathname === '/p/live-b/ping') {
    e.respondWith(new Response('from-home-b-sw', { headers: { 'content-type': 'text/plain' } }));
  }
});
`;

function createFirstVisitHarness() {
  let phase: Phase = 'home-a';
  let dropMarkerCookie = false;
  let cachedFormerHits = 0;
  let clearHeaderResponses: string[] = [];
  let server: http.Server;
  let origin = '';

  test.beforeAll(async () => {
    server = http.createServer((req, res) => {
      const parsedUrl = new URL(req.url ?? '/', 'http://localhost');
      const path = parsedUrl.pathname;
      const cookies = parseCookies(req.headers.cookie);
      const secMode = String(req.headers['sec-fetch-mode'] ?? '').toLowerCase();
      const secDest = String(req.headers['sec-fetch-dest'] ?? '').toLowerCase();
      const accept = String(req.headers['accept'] ?? '').toLowerCase();
      const isSwScript = String(req.headers['service-worker'] ?? '').toLowerCase() === 'script';
      const isTopNav =
        req.method === 'GET' &&
        !isSwScript &&
        path !== '/auth/callback' &&
        (secMode || secDest
          ? secMode === 'navigate' && secDest === 'document'
          : path === '/auth/login' || accept.includes('text/html'));

      if (path === '/cached-former') {
        cachedFormerHits += 1;
        res.writeHead(200, { 'content-type': 'text/plain', 'cache-control': 'private, max-age=31536000, immutable' });
        res.end('former-cached-bytes');
        return;
      }

      if (phase === 'home-a') {
        if (path === '/p/old-share/sw.js') {
          res.writeHead(200, { 'content-type': 'text/javascript; charset=utf-8', 'cache-control': 'no-store' });
          res.end(HOME_A_SHOW_SW);
          return;
        }
        res.writeHead(200, {
          'content-type': 'text/html; charset=utf-8',
          'cache-control': 'no-store',
          'set-cookie': [
            `${MARKER_COOKIE_LOCAL}=${HOME_A_MARKER}; Path=/; HttpOnly; SameSite=Lax`,
            'vibe_csrf_token=former-csrf-planted; Path=/; SameSite=Strict',
            'former_planted=big-stale-value; Path=/; SameSite=Lax',
          ],
        });
        res.end(HOME_A_PAGE);
        return;
      }

      // Home B (either switch off or switch on)
      const markerMatches = cookies[MARKER_COOKIE_LOCAL] === HOME_B_MARKER;
      const sessionMatches = cookies['vibe_session_local'] === HOME_B_SESSION;
      const knowsHomeB = markerMatches || sessionMatches;

      // Narrowed second belt: missing non-/push-sw.js worker script -> self-unregistering worker.
      if (phase === 'home-b-on' && isSwScript && path !== '/push-sw.js') {
        if (path === '/p/live-b/sw.js') {
          res.writeHead(200, { 'content-type': 'text/javascript; charset=utf-8', 'cache-control': 'no-store' });
          res.end(HOME_B_REAL_SHOW_SW);
          return;
        }
        const headers: Record<string, string | string[]> = {
          'content-type': 'text/javascript; charset=utf-8',
          'cache-control': 'no-store',
          'x-content-type-options': 'nosniff',
        };
        const swCookies: string[] = [];
        if (!knowsHomeB) {
          headers['clear-site-data'] = FVC.clear_site_data;
          clearHeaderResponses.push(`SW:${path}`);
          swCookies.push(...expireRequestCookies(path, cookies, new Set([MARKER_COOKIE_LOCAL])));
        }
        if (!markerMatches && !dropMarkerCookie) {
          swCookies.push(
            `${MARKER_COOKIE_LOCAL}=${HOME_B_MARKER}; Path=/; Max-Age=${FVC.marker_cookie_max_age}; HttpOnly; SameSite=Lax`,
          );
        }
        if (swCookies.length) headers['set-cookie'] = swCookies;
        res.writeHead(200, headers);
        res.end(FVC.unregister_worker);
        return;
      }

      if (path === '/p/old-share/sw.js') {
        res.writeHead(404, { 'content-type': 'text/plain', 'cache-control': 'no-store' });
        res.end('not found');
        return;
      }
      if (path === '/p/live-b/sw.js') {
        res.writeHead(200, { 'content-type': 'text/javascript; charset=utf-8', 'cache-control': 'no-store' });
        res.end(HOME_B_REAL_SHOW_SW);
        return;
      }

      const extraHeaders: Record<string, string | string[]> = {};
      const setCookies: string[] = [];
      const protectedForRoute = new Set<string>([MARKER_COOKIE_LOCAL]);
      if (path === '/auth/login') protectedForRoute.add('vibe_oauth_state');

      if (phase === 'home-b-on' && isTopNav && !markerMatches) {
        if (!knowsHomeB) {
          extraHeaders['clear-site-data'] = FVC.clear_site_data;
          clearHeaderResponses.push(path);
          setCookies.push(...expireRequestCookies(path, cookies, protectedForRoute));
        }
        extraHeaders['cache-control'] = 'no-store';
        if (!dropMarkerCookie) {
          setCookies.push(
            `${MARKER_COOKIE_LOCAL}=${HOME_B_MARKER}; Path=/; Max-Age=${FVC.marker_cookie_max_age}; HttpOnly; SameSite=Lax`,
          );
        }
      }

      if (path === '/auth/login') {
        setCookies.push('vibe_oauth_state=ok-state; Path=/; HttpOnly; SameSite=Lax');
        res.writeHead(302, {
          ...extraHeaders,
          location: '/auth/callback?state=ok-state',
          'set-cookie': setCookies,
        });
        res.end();
        return;
      }

      if (path === '/auth/callback') {
        const stateCookie = cookies['vibe_oauth_state'];
        const stateParam = parsedUrl.searchParams.get('state');
        if (!stateCookie || stateCookie !== stateParam) {
          res.writeHead(400, { 'content-type': 'text/plain' });
          res.end('invalid_oauth_state');
          return;
        }
        res.writeHead(302, {
          location: '/?signed_in=1',
          'set-cookie': `vibe_session_local=${HOME_B_SESSION}; Path=/; HttpOnly; SameSite=Lax`,
        });
        res.end();
        return;
      }

      if (path === '/new-device') {
        const headers: Record<string, string | string[]> = {
          'content-type': 'text/html; charset=utf-8',
          'cache-control': 'no-store',
          ...extraHeaders,
        };
        if (setCookies.length) headers['set-cookie'] = setCookies;
        res.writeHead(200, headers);
        res.end(
          `<!doctype html><title>New Device</title><div id="secret"></div><script>` +
            `document.getElementById('secret').textContent = location.hash;` +
            `</script>`,
        );
        return;
      }

      if (path === '/p/old-share/') {
        const headers: Record<string, string | string[]> = {
          'content-type': 'text/html; charset=utf-8',
          'cache-control': 'no-store',
          ...extraHeaders,
        };
        if (setCookies.length) headers['set-cookie'] = setCookies;
        res.writeHead(404, headers);
        res.end('<!doctype html><title>Not Found</title><div id="who">home-b-404</div>');
        return;
      }

      const headers: Record<string, string | string[]> = {
        'content-type': 'text/html; charset=utf-8',
        'cache-control': 'no-store',
        ...extraHeaders,
      };
      if (setCookies.length) headers['set-cookie'] = setCookies;
      res.writeHead(200, headers);
      res.end(
        `<!doctype html><title>Home B</title>` +
          `<div id="who">home-b</div>` +
          `<div id="authed">${sessionMatches ? 'yes' : 'no'}</div>`,
      );
    });

    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
    origin = `http://localhost:${(server.address() as AddressInfo).port}`;
  });

  test.afterAll(async () => {
    await new Promise((resolve) => server.close(resolve));
  });

  test.beforeEach(async ({ context }) => {
    const isolation = '../../scripts/safe-browser.mjs';
    const { installBrowserIsolation } = (await import(isolation)) as {
      installBrowserIsolation: (target: typeof context) => Promise<void>;
    };
    await installBrowserIsolation(context);
    phase = 'home-a';
    dropMarkerCookie = false;
    cachedFormerHits = 0;
    clearHeaderResponses = [];
  });

  async function seedHomeA(page: Page) {
    phase = 'home-a';
    await page.goto(`${origin}/`);
    await page.waitForFunction(() => (window as unknown as { __seededHomeA?: boolean }).__seededHomeA === true);
    await page.goto(`${origin}/p/old-share/`);
    await expect(page.locator('#who')).toHaveText('from-home-a');
  }

  async function inspectOrigin(page: Page) {
    return page.evaluate(async () => ({
      draft: localStorage.getItem('avibe.session-drafts.v1'),
      databases: (await indexedDB.databases()).map((d) => d.name ?? '').sort(),
      caches: await caches.keys(),
      workers: (await navigator.serviceWorker.getRegistrations()).map((r) => r.scope),
      cookie: document.cookie,
    }));
  }

  return {
    get origin() {
      return origin;
    },
    get clearHeaderResponses() {
      return clearHeaderResponses;
    },
    get cachedFormerHits() {
      return cachedFormerHits;
    },
    setPhase(next: Phase) {
      phase = next;
    },
    setDropMarkerCookie(drop: boolean) {
      dropMarkerCookie = drop;
    },
    seedHomeA,
    inspectOrigin,
  };
}

const harness = createFirstVisitHarness();

test('control (switch off) leaves Home A SW, storage, cookies, and HTTP cache readable on Home B', async ({ page }) => {
  await harness.seedHomeA(page);
  harness.setPhase('home-b-off');

  // Former Show Page SW still hijacks /p/old-share/ with Home A's fake content.
  await page.goto(`${harness.origin}/p/old-share/`);
  await expect(page.locator('#who')).toHaveText('from-home-a');

  // Home A's storage, planted cookies, and HTTP cache remain readable on Home B.
  await page.goto(`${harness.origin}/`);
  const state = await harness.inspectOrigin(page);
  expect(state.draft).toBe('former-holder-draft');
  expect(state.databases).toEqual(['avibe-local-store']);
  expect(state.caches).toEqual(['home-a-show-cache']);
  expect(state.workers.length).toBe(1);
  expect(state.cookie).toContain('vibe_csrf_token=former-csrf-planted');
  expect(state.cookie).toContain('former_planted=big-stale-value');

  const hitsBefore = harness.cachedFormerHits;
  const cachedBody = await page.evaluate(async () => (await fetch('/cached-former')).text());
  expect(cachedBody).toBe('former-cached-bytes');
  expect(harness.cachedFormerHits).toBe(hitsBefore);
});

test('treatment (switch on) expires foreign cookies, clears Chromium storage/SW/cache once, and stamps marker', async ({
  context,
  page,
  browserName,
}) => {
  await harness.seedHomeA(page);
  harness.setPhase('home-b-on');

  // First top-level navigation to Home B sends Clear-Site-Data, expires foreign cookies, and stamps marker.
  await page.goto(`${harness.origin}/`);
  await expect(page.locator('#who')).toHaveText('home-b');
  expect(harness.clearHeaderResponses).toEqual(['/']);

  // Both Chromium and WebKit expire former-holder cookies (vibe_csrf_token, former_planted) and keep Home B marker.
  const cookies = await context.cookies(harness.origin);
  expect(cookies.find((c) => c.name === 'vibe_csrf_token')).toBeUndefined();
  expect(cookies.find((c) => c.name === 'former_planted')).toBeUndefined();
  expect(cookies.find((c) => c.name === MARKER_COOKIE_LOCAL)?.value).toBe(HOME_B_MARKER);

  if (browserName === 'chromium') {
    // Chromium honors Clear-Site-Data: "cache", "storage" synchronously (evicting storage, caches, HTTP cache, SW).
    await expect.poll(async () => (await harness.inspectOrigin(page)).workers).toEqual([]);
    const state = await harness.inspectOrigin(page);
    expect(state).toMatchObject({ draft: null, databases: [], caches: [], workers: [] });

    const hitsBefore = harness.cachedFormerHits;
    await page.evaluate(async () => (await fetch('/cached-former')).text());
    expect(harness.cachedFormerHits).toBe(hitsBefore + 1);

    // Second navigation presents the marker cookie -> NO Clear-Site-Data header, and /p/old-share/ is real 404.
    await page.goto(`${harness.origin}/p/old-share/`);
    await expect(page.locator('#who')).toHaveText('home-b-404');
    expect(harness.clearHeaderResponses).toEqual(['/']);
  } else {
    // WebKit ignores Clear-Site-Data header-only storage eviction (documented stated limit);
    // verify the marker cookie is stamped so the second navigation does not re-send Clear-Site-Data.
    await page.goto(`${harness.origin}/`);
    expect(harness.clearHeaderResponses).toEqual(['/']);
  }
});

test('existing signed-in Home B browser keeps its draft, session, and cookies untouched and gets marker stamped', async ({
  context,
  page,
}) => {
  harness.setPhase('home-b-off');
  await context.addCookies([
    { name: 'vibe_session_local', value: HOME_B_SESSION, url: harness.origin, httpOnly: true, sameSite: 'Lax' },
    { name: 'vibe_csrf_token', value: 'live-home-b-csrf', url: harness.origin, sameSite: 'Strict' },
  ]);
  await page.goto(`${harness.origin}/`);
  await expect(page.locator('#authed')).toHaveText('yes');
  await page.evaluate(() => {
    localStorage.setItem('avibe.session-drafts.v1', 'my-half-written-message');
  });

  // New version rolls out (switch on).
  harness.setPhase('home-b-on');
  await page.goto(`${harness.origin}/`);
  await expect(page.locator('#authed')).toHaveText('yes');
  expect(harness.clearHeaderResponses).toEqual([]);

  // Draft, session, and live CSRF cookie are untouched, and marker cookie is now stamped.
  expect(await page.evaluate(() => localStorage.getItem('avibe.session-drafts.v1'))).toBe('my-half-written-message');
  const cookies = await context.cookies(harness.origin);
  expect(cookies.find((c) => c.name === 'vibe_session_local')?.value).toBe(HOME_B_SESSION);
  expect(cookies.find((c) => c.name === 'vibe_csrf_token')?.value).toBe('live-home-b-csrf');
  expect(cookies.find((c) => c.name === MARKER_COOKIE_LOCAL)?.value).toBe(HOME_B_MARKER);
});

test('cleared browser signs in first try via ordinary OAuth and via /new-device#<secret> mail link', async ({
  context,
  page,
  browserName,
}) => {
  // Road 1: ordinary sign-in from a dirty former-holder browser.
  await harness.seedHomeA(page);
  harness.setPhase('home-b-on');
  await page.goto(`${harness.origin}/auth/login`);
  await expect(page.locator('#authed')).toHaveText('yes');
  expect(harness.clearHeaderResponses).toEqual(['/auth/login']);
  if (browserName === 'chromium') {
    expect(await page.evaluate(() => localStorage.getItem('avibe.session-drafts.v1'))).toBeNull();
  }

  // Road 2: fresh dirty browser opening /new-device#<secret> mail link directly.
  const secondContext = await context.browser()!.newContext();
  try {
    const isolation = '../../scripts/safe-browser.mjs';
    const { installBrowserIsolation } = (await import(isolation)) as {
      installBrowserIsolation: (target: typeof secondContext) => Promise<void>;
    };
    await installBrowserIsolation(secondContext);
    const secondPage = await secondContext.newPage();
    await harness.seedHomeA(secondPage);
    harness.setPhase('home-b-on');

    await secondPage.goto(`${harness.origin}/new-device#one-time-secret-xyz`);
    // Fragment survives Clear-Site-Data and reaches the page script on the first try.
    await expect(secondPage.locator('#secret')).toHaveText('#one-time-secret-xyz');
    if (browserName === 'chromium') {
      expect(await secondPage.evaluate(() => localStorage.getItem('avibe.session-drafts.v1'))).toBeNull();
    }
  } finally {
    await secondContext.close();
  }
});

test('browser refusing marker cookie re-clears harmlessly before sign-in and still signs in first try', async ({
  page,
}) => {
  await harness.seedHomeA(page);
  harness.setPhase('home-b-on');
  harness.setDropMarkerCookie(true);

  await page.goto(`${harness.origin}/`);
  expect(harness.clearHeaderResponses).toEqual(['/']);

  await page.goto(`${harness.origin}/`);
  expect(harness.clearHeaderResponses).toEqual(['/', '/']);

  await page.goto(`${harness.origin}/auth/login`);
  await expect(page.locator('#authed')).toHaveText('yes');
  await page.evaluate(() => localStorage.setItem('avibe.session-drafts.v1', 'after-signin-draft'));
  const clearsBeforeNav = harness.clearHeaderResponses.length;
  await page.goto(`${harness.origin}/`);
  expect(harness.clearHeaderResponses.length).toBe(clearsBeforeNav);
  expect(await page.evaluate(() => localStorage.getItem('avibe.session-drafts.v1'))).toBe('after-signin-draft');
});

test('narrowed second belt evicts missing former Show Page worker while preserving Home B real Show Page worker', async ({
  page,
}) => {
  await harness.seedHomeA(page);
  harness.setPhase('home-b-on');

  // Navigate directly into /p/old-share/ where the old SW intercepts HTML, then run SW update check.
  await page.goto(`${harness.origin}/p/old-share/`);
  await page.evaluate(async () => {
    const reg = await navigator.serviceWorker.getRegistration('/p/old-share/');
    await reg?.update();
  });
  await expect.poll(async () => (await harness.inspectOrigin(page)).workers).toEqual([]);

  // Now register a REAL Show Page worker served by Home B -> must stay active and serve normally.
  await page.goto(`${harness.origin}/`);
  await page.evaluate(async () => {
    const reg = await navigator.serviceWorker.register('/p/live-b/sw.js', { scope: '/p/live-b/' });
    if (!reg.active) {
      const sw = reg.installing || reg.waiting;
      if (sw) {
        await new Promise<void>((resolve) => {
          if (sw.state === 'activated') return resolve();
          sw.addEventListener('statechange', () => {
            if (sw.state === 'activated') resolve();
          });
        });
      }
    }
  });
  await page.goto(`${harness.origin}/p/live-b/`);
  const ping = await page.evaluate(async () => (await fetch('/p/live-b/ping')).text());
  expect(ping).toBe('from-home-b-sw');
});
