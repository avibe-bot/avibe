/* @vitest-environment jsdom */
// Searching the list of letters: one question per pause in typing, and never an older answer over a newer one.
import { act, cleanup, renderHook } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { ApiContext } from '@/context/apiContextInstance';
import type { ApiContextType } from '@/context/ApiContext';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import { RouteSurfaceActiveContext } from '@/lib/routeSurfaceActivity';
import { OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';

const apiFetchMock = vi.hoisted(() => vi.fn<(path: string, init?: RequestInit) => Promise<Response>>());
vi.mock('@/lib/apiFetch', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/apiFetch')>()),
  apiFetch: (path: string, init?: RequestInit) => apiFetchMock(path, init),
}));

import { useLettersList } from './useLettersList';

const wrapper = ({ children }: { children: ReactNode }) => (
  <RouteSurfaceActiveContext.Provider value>
    <ApiContext.Provider value={{ connectWorkbenchEvents: () => () => {} } as unknown as ApiContextType}>
      <InstanceAuthorizationContext.Provider value={{ capabilities: OWNER_INSTANCE_CAPABILITIES, letters: true } as never}>{children}</InstanceAuthorizationContext.Provider>
    </ApiContext.Provider>
  </RouteSurfaceActiveContext.Provider>
);
const page = (id: string, next: string | null = null) =>
  Response.json({
    next,
    letters: [{
      id, at: '2026-12-26T01:00:00Z', mine: false, box: 'letters', who: { kind: 'friend', id: 'f1', name: null, address: 'wang@harbor' },
      partner: { bot: 'main', name: '歪比' }, title: '', first: id, files: 0, read: true, state: null, reason: null,
    }],
  });
const asked = () => apiFetchMock.mock.calls.map(([path]) => new URLSearchParams(path.split('?')[1]).get('q'));
const mount = () => renderHook(({ q }) => useLettersList({ tab: 'all', card: null, bot: null, like: null, q }), { wrapper, initialProps: { q: '' } });
const settle = (ms = 0) => act(() => vi.advanceTimersByTimeAsync(ms));

beforeEach(() => { vi.useFakeTimers(); });
afterEach(() => { cleanup(); vi.useRealTimers(); apiFetchMock.mockReset(); });

it('asks once per pause in typing, keeps what is shown until the answer, and begins at the first page', async () => {
  apiFetchMock.mockImplementation(async (path) => (path.includes('q=') ? page('found') : page('all', '2026|all')));
  const { result, rerender } = mount();
  await settle();
  act(() => result.current.more());
  await settle();
  apiFetchMock.mockClear();
  for (const q of ['z', 'zh', ' zhang ']) {
    rerender({ q });
    await settle(100);
  }
  expect(asked()).toEqual([]);
  expect(result.current.rows[0].id).toBe('all');
  await settle(250);
  expect(asked()).toEqual(['zhang']);
  expect(result.current.rows.map((row) => row.id)).toEqual(['found']);
  await settle(60_000);
  expect(asked()).toEqual(['zhang']); // The open list asks again by itself, a search does not.
  rerender({ q: '' });
  await settle(250);
  expect(asked()).toEqual(['zhang', null]);
  await settle(15_000);
  expect(asked()).toEqual(['zhang', null, null]);
});

it('never lets the answer to an older search stand over a newer one', async () => {
  let slow: (value: Response) => void = () => {};
  apiFetchMock.mockImplementation((path) =>
    path.includes('q=slow') ? new Promise((resolve) => { slow = resolve; }) : Promise.resolve(page(path.includes('q=quick') ? 'quick' : 'all')));
  const { result, rerender } = mount();
  await settle();
  rerender({ q: 'slow' });
  await settle(250);
  rerender({ q: 'quick' });
  await settle(250);
  expect(result.current.rows[0].id).toBe('quick');
  slow(page('slow'));
  await settle();
  expect(result.current.rows[0].id).toBe('quick');
});

it('is loading from the first key until the answer for these words is in, so nobody reads "nothing found" too early', async () => {
  let answer: (value: Response) => void = () => {};
  const none = () => Response.json({ letters: [], next: null });
  apiFetchMock.mockImplementation((path) => (path.includes('q=slow') ? new Promise((resolve) => { answer = resolve; }) : Promise.resolve(none())));
  const { result, rerender } = mount();
  await settle();
  expect([result.current.loading, result.current.searched]).toEqual([false, '']);
  rerender({ q: 'slow' });
  expect(result.current.loading).toBe(true);
  await settle(250);
  expect(result.current.loading).toBe(true);
  answer(none());
  await settle();
  expect([result.current.loading, result.current.searched]).toEqual([false, 'slow']);
  apiFetchMock.mockImplementation(async () => Response.json({ error: 'unavailable' }, { status: 503 }));
  rerender({ q: 'other' });
  await settle(250);
  expect(result.current.loading).toBe(false); // It failed, and the page says that.
});

it('asks nothing by itself while he types, and takes a pasted tab for a space', async () => {
  apiFetchMock.mockImplementation(async () => page('all'));
  const { rerender } = mount();
  await settle(14_900);
  apiFetchMock.mockClear();
  rerender({ q: 'wang\t\u0007 acme\n' });
  await settle(200);
  expect(asked()).toEqual([]);
  await settle(100);
  expect(asked()).toEqual(['wang acme']);
});
