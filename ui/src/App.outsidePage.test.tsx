// @vitest-environment jsdom
import { act, cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import './i18n';

vi.hoisted(() => {
  vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addEventListener: () => {}, removeEventListener: () => {} }));
});

const asked: string[] = [];
beforeEach(() => {
  asked.length = 0;
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const path = new URL(String(input instanceof Request ? input.url : input), window.location.origin).pathname;
    asked.push(path);
    if (path === '/api/csrf-token') return Response.json({ csrf_token: 'c' });
    if (path === '/auth/new-device') {
      return Response.json({ state: 'ask', device: { name: 'Safari · iPhone', kind: 'browser', account: 'max@example.test', at: 1_798_704_000, ip: null, country: null, via: null } });
    }
    if (path === '/auth/new-device/passkey') return Response.json({ state: 'stray', device: { name: 'Safari · iPhone', kind: 'browser', account: 'max@example.test', at: 1_798_704_000, country: null, via: null } });
    if (path === '/auth/new-device/wait') {
      return Response.json({ state: 'waiting', known: true, until: 1_798_790_400, device: { name: 'Safari · iPhone', kind: 'browser', at: 1_798_704_000, ip: null, country: null, via: null } });
    }
    // What an instance answers whoever is not signed in: any of it would send this reader to the sign-in.
    return Response.json({ error: 'remote_access_login_required' }, { status: 401 });
  }));
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it('the page behind the link in the mail asks for nothing that needs a sign-in, in the whole app', async () => {
  window.history.replaceState(null, '', `/new-device#${'T'.repeat(43)}`);
  const { default: App } = await import('./App');
  asked.length = 0;
  await act(async () => { render(<App />); });
  expect(await screen.findByText('Safari · iPhone', {}, { timeout: 10_000 })).toBeTruthy();
  expect(new Set(asked)).toEqual(new Set(['/api/csrf-token', '/auth/new-device']));
  expect(window.location.pathname + window.location.hash).toBe('/new-device');
}, 30_000);

it('neither does the page of a device that waits to be confirmed', async () => {
  window.history.replaceState(null, '', '/new-device/wait?next=%2Finbox');
  const { default: App } = await import('./App');
  asked.length = 0;
  await act(async () => { render(<App />); });
  expect(await screen.findByText('Safari · iPhone', {}, { timeout: 10_000 })).toBeTruthy();
  expect(new Set(asked)).toEqual(new Set(['/auth/new-device/wait']));
  expect(window.location.pathname).toBe('/new-device/wait');
}, 30_000);

it('neither does the page the passkey comes back to, in a browser that asked for none', async () => {
  window.history.replaceState(null, '', `/new-device/passkey#${btoa('{"id":"k"}')}`);
  const { default: App } = await import('./App');
  asked.length = 0;
  await act(async () => { render(<App />); });
  expect(await screen.findByText('max@example.test', {}, { timeout: 10_000 })).toBeTruthy();
  expect([...new Set(asked)].filter((each) => !['/api/csrf-token', '/auth/new-device/passkey', '/auth/new-device/wait'].includes(each))).toEqual([]);
  expect(window.location.pathname + window.location.hash).toBe('/new-device/passkey');
}, 30_000);
