/** @vitest-environment jsdom */
import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { useAuthAccount } from './useAuthAccount';

const api = vi.hoisted(() => ({ getAuthSession: vi.fn(async () => ({ remote: true, authenticated: true, email: 'max@example.test' })), signOut: vi.fn() }));
vi.mock('../context/ApiContext', () => ({ useApi: () => api }));
const went = vi.fn();
beforeEach(() => { went.mockReset(); vi.stubGlobal('location', { ...window.location, assign: went }); });
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it.each([
  ['signed out, he stands on the page that says so, and nothing leads back in', async () => ({ ok: true }), '/new-device/wait?left'],
  ['not recorded, nothing says that he is signed out', async () => { throw new Error('503'); }, '/'],
])('%s', async (_name, answer, to) => {
  api.signOut.mockImplementation(answer);
  const { result } = renderHook(() => useAuthAccount());
  await waitFor(() => expect(result.current.email).toBe('max@example.test'));
  await act(() => result.current.signOut());
  expect(went.mock.calls).toEqual([[to]]);
});
