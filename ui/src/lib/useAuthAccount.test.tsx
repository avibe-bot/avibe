/** @vitest-environment jsdom */
import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { pathAfterSession, reportRemoteAuthorizationState } from './remoteAuth';
import { markSignedOut, signedOutHere } from './signedOutHere';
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
  ['not recorded, nothing says that he is signed out', async () => { throw new Error('503'); }, '/', true, false],
  ['the phone App keeps its own account', async () => ({ ok: true }), '/', false, false],
])('%s', async (_name, answer, to, account, marked) => {
  shell.native = !account;
  api.signOut.mockImplementation(answer);
  await press();
  expect(went.mock.calls).toEqual([[to]]);
  expect(api.signOut.mock.calls).toEqual([[account]]);
  expect(signedOutHere()).toBe(marked);
});

it('is not overtaken by what a page does by itself when its session ends', async () => {
  // The sign-out ends this tab's own event stream, which asks how it stands and then goes to the sign-in. Another tab does the same.
  api.signOut.mockImplementation(async () => {
    reportRemoteAuthorizationState('login_required');
    await new Promise((done) => setTimeout(done, 50));
    return { ok: true };
  });
  await press();
  await waitFor(() => expect(went.mock.calls.length).toBe(2), { timeout: 3_000 });
  expect([...new Set(went.mock.calls.flat())]).toEqual(['/new-device/wait?left']);
  expect(pathAfterSession('/chat/1')).toBe('/new-device/wait?left');
  markSignedOut(false);
  expect(pathAfterSession('/chat/1')).toBe('/auth/login?next=%2Fchat%2F1');
});
