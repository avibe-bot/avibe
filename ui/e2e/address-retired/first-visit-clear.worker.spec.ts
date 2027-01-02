// Cross-engine (Chromium + WebKit) proof of the narrowed second belt for
// active managed addresses: a missing former Show Page worker script receives
// the self-unregistering worker and unregisters itself even without
// Clear-Site-Data header support (e.g. WebKit), while a real Show Page worker
// served by the present holder stays active untouched.
import { expect, test } from '@playwright/test';
import http from 'node:http';
import type { AddressInfo } from 'node:net';
import { fixture } from './support';

const FVC = fixture.first_visit_clear;

const FORMER_SW = `
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (e) => e.waitUntil(self.clients.claim()));
self.addEventListener('fetch', (e) => {
  const url = new URL(e.request.url);
  if (url.pathname === '/p/former-share/') {
    e.respondWith(new Response('<!doctype html><div id="who">from-former</div>', {
      headers: { 'content-type': 'text/html; charset=utf-8' },
    }));
  }
});
`;

const PRESENT_SW = `
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (e) => e.waitUntil(self.clients.claim()));
self.addEventListener('fetch', (e) => {
  const url = new URL(e.request.url);
  if (url.pathname === '/p/present-share/ping') {
    e.respondWith(new Response('from-present-sw', { headers: { 'content-type': 'text/plain' } }));
  }
});
`;

let phase: 'former' | 'present' = 'former';
let server: http.Server;
let origin = '';

test.beforeAll(async () => {
  server = http.createServer((req, res) => {
    const path = (req.url ?? '/').split('?')[0];
    const isSwScript = String(req.headers['service-worker'] ?? '').toLowerCase() === 'script';

    if (phase === 'former') {
      if (path === '/p/former-share/sw.js') {
        res.writeHead(200, { 'content-type': 'text/javascript; charset=utf-8', 'cache-control': 'no-store' });
        res.end(FORMER_SW);
        return;
      }
      res.writeHead(200, { 'content-type': 'text/html; charset=utf-8', 'cache-control': 'no-store' });
      res.end('<!doctype html><title>Former</title>');
      return;
    }

    if (path === '/p/present-share/sw.js') {
      res.writeHead(200, { 'content-type': 'text/javascript; charset=utf-8', 'cache-control': 'no-store' });
      res.end(PRESENT_SW);
      return;
    }

    if (isSwScript && path === '/p/former-share/sw.js') {
      // Narrowed second belt without Clear-Site-Data header so WebKit proves SW eviction directly.
      res.writeHead(200, {
        'content-type': 'text/javascript; charset=utf-8',
        'cache-control': 'no-store',
        'x-content-type-options': 'nosniff',
      });
      res.end(FVC.unregister_worker);
      return;
    }

    res.writeHead(200, { 'content-type': 'text/html; charset=utf-8', 'cache-control': 'no-store' });
    res.end('<!doctype html><title>Present</title><div id="who">from-present</div>');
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
  phase = 'former';
});

test('missing former Show Page worker self-unregisters on update while present Show Page worker stays active', async ({
  page,
}) => {
  await page.goto(`${origin}/`);
  await page.evaluate(async () => {
    await navigator.serviceWorker.register('/p/former-share/sw.js', { scope: '/p/former-share/' });
    await navigator.serviceWorker.ready;
  });
  await page.goto(`${origin}/p/former-share/`);
  await expect(page.locator('#who')).toHaveText('from-former');

  // Switch to present holder: update of missing former SW returns UNREGISTER_WORKER.
  phase = 'present';
  await page.evaluate(async () => {
    const reg = await navigator.serviceWorker.getRegistration('/p/former-share/');
    await reg?.update();
  });
  await expect
    .poll(async () => page.evaluate(async () => (await navigator.serviceWorker.getRegistrations()).length))
    .toBe(0);

  await page.goto(`${origin}/p/former-share/`);
  await expect(page.locator('#who')).toHaveText('from-present');

  // A real Show Page worker served by the present holder stays active and answers fetches.
  await page.evaluate(async () => {
    await navigator.serviceWorker.register('/p/present-share/sw.js', { scope: '/p/present-share/' });
    await navigator.serviceWorker.ready;
  });
  await page.goto(`${origin}/p/present-share/`);
  await expect
    .poll(async () => page.evaluate(async () => (await fetch('/p/present-share/ping')).text()))
    .toBe('from-present-sw');
});
