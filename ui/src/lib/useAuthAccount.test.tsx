/** @vitest-environment jsdom */
import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { ApiError } from './apiClient/transport';
import { pathAfterSession, reportRemoteAuthorizationState } from './remoteAuth';
import { leadsItself, leadThisTab, markSignedOut, signedOutHere } from './signedOutHere';
import { useAuthAccount } from './useAuthAccount';

const api = vi.hoisted(() => ({ getAuthSession: vi.fn(async () => ({ remote: true, authenticated: true, email: 'max@example.test' })), signOut: vi.fn() }));
const shell = vi.hoisted(() => ({ native: false }));
vi.mock('../context/ApiContext', () => ({ useApi: () => api }));
vi.mock('./native', async (real) => ({ ...await real<object>(), isNativeShell: () => shell.native }));
const went = vi.fn();
beforeEach(() => {
  went.mockReset();
  api.signOut.mockReset();
  shell.native = false;
  markSignedOut(false);
  leadThisTab(false);
  vi.stubGlobal('location', { ...window.location, pathname: '/chat/1', search: '', assign: went });
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });
const press = async () => {
  const { result } = renderHook(() => useAuthAccount());
  await waitFor(() => expect(result.current.email).toBe('max@example.test'));
  await act(() => result.current.signOut());
};

it.each([
  ['signed out, he stands on the page that says so, and nothing leads back in', async () => ({ ok: true }), '/new-device/wait?left', true, true],
  ['not recorded, nothing says that he is signed out', async () => { throw new ApiError('not recorded', 503, 'remote_logout_unavailable'); }, '/', true, false],
  ['the line broke behind the sign-out, which is no answer of the Avibe', async () => { throw new ApiError('bad gateway', 502, null); }, '/', true, true],
  ['no answer at all, he may well be signed out', async () => { throw new TypeError('Failed to fetch'); }, '/', true, true],
  ['the phone App keeps its own account', async () => ({ ok: true }), '/', false, false],
])('%s', async (_name, answer, to, account, marked) => {
  shell.native = !account;
  api.signOut.mockImplementation(answer);
  await press();
  expect(went.mock.calls).toEqual([[to]]);
  expect(api.signOut.mock.calls).toEqual([[account, account]]);
  expect(signedOutHere()).toBe(marked);
});

it('goes by avibe.bot only where a page can go there and come back', async () => {
  api.signOut.mockResolvedValue({ ok: true });
  window.__AVIBE_DESKTOP_SHELL__ = true;
  try { await press(); } finally { delete window.__AVIBE_DESKTOP_SHELL__; }
  expect(api.signOut.mock.calls).toEqual([[true, false]]);
  expect(went.mock.calls).toEqual([['/new-device/wait?left']]);
});

it('does not stay at his chats when avibe.bot does not answer this browser', async () => {
  const way = 'https://avibe.bot/oauth/sign-out?link=x';
  api.signOut.mockResolvedValue({ ok: true, go: way });
  const { result } = renderHook(() => useAuthAccount());
  await waitFor(() => expect(result.current.email).toBe('max@example.test'));
  const other = renderHook(() => useAuthAccount());
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    await act(() => result.current.signOut());
    await act(() => other.result.current.signOut());  // From a second menu, while the first is on its way.
    await act(() => vi.advanceTimersByTimeAsync(7_000));
    expect([went.mock.calls, leadsItself(), api.signOut.mock.calls.length]).toEqual([[[way]], true, 1]);
    await act(() => vi.advanceTimersByTimeAsync(1_500));
  } finally { vi.useRealTimers(); }
  expect([went.mock.calls, leadsItself()]).toEqual([[[way], ['/new-device/wait?left']], false]);
});

it('shows nothing of the page he left when the browser brings it back from memory', async () => {
  const replaced = vi.fn();
  const at = (pathname: string) => vi.stubGlobal('location', { ...window.location, pathname, search: '', assign: went, replace: replaced });
  const back = (persisted: boolean) => window.dispatchEvent(Object.assign(new Event('pageshow'), { persisted }));
  at('/chat/1');
  api.signOut.mockResolvedValue({ ok: true, go: 'https://avibe.bot/oauth/sign-out?link=x' });
  await press();
  expect(leadsItself()).toBe(true);
  back(false);
  expect(replaced).not.toHaveBeenCalled();
  back(true);
  expect(replaced.mock.calls).toEqual([['/new-device/wait?left']]);
  expect(leadsItself()).toBe(false);
  // The page that says so stays, and so does one of somebody who is in.
  for (const path of ['/new-device/wait', '/new-device']) {
    at(path);
    back(true);
  }
  at('/chat/1');
  markSignedOut(false);
  back(true);
  expect(replaced).toHaveBeenCalledOnce();
});

it('does not stay at his chats when the answer to the sign-out is lost', async () => {
  // Leaving, the browser gives the request up, and that is no answer either.
  api.signOut.mockImplementation(() => { setTimeout(() => reportRemoteAuthorizationState('login_required'), 20); return new Promise((_, fail) => { went.mockImplementationOnce(() => fail(new TypeError('Failed to fetch'))); }); });
  const { result } = renderHook(() => useAuthAccount());
  await waitFor(() => expect(result.current.email).toBe('max@example.test'));
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    act(() => { void result.current.signOut(); });
    await act(() => vi.advanceTimersByTimeAsync(3_500));
    expect(went).not.toHaveBeenCalled();  // So long the Avibe may ask.
    await act(() => vi.advanceTimersByTimeAsync(5_000));
  } finally { vi.useRealTimers(); }
  expect([...new Set(went.mock.calls.flat())]).toEqual(['/']);
  expect(leadsItself()).toBe(false);
  expect(pathAfterSession('/')).toBe('/new-device/wait?left');
});

it('is not overtaken by what a page does by itself when its session ends', async () => {
  // The sign-out ends this tab's own event stream, which asks how it stands and then leads to where a signed-out page goes: past
  // avibe.bot, before the answer has said that the way goes by there.
  const way = 'https://avibe.bot/oauth/sign-out?link=x';
  api.signOut.mockImplementation(async () => {
    reportRemoteAuthorizationState('login_required');
    await new Promise((done) => setTimeout(done, 50));
    return { ok: true, go: way };
  });
  await press();
  await new Promise((done) => setTimeout(done, 300));
  expect(went.mock.calls).toEqual([[way]]);
  expect(pathAfterSession('/chat/1')).toBe('/new-device/wait?left');
  markSignedOut(false);
  expect(pathAfterSession('/chat/1')).toBe('/auth/login?next=%2Fchat%2F1');
});
