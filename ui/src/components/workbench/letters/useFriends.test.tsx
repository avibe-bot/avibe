/* @vitest-environment jsdom */

import { act, cleanup, renderHook } from '@testing-library/react';
import { type ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ApiContext } from '@/context/apiContextInstance';
import type { ApiContextType } from '@/context/ApiContext';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import {
  createFakeFriendsServer,
  FRIENDS_SCENE_FIXTURES,
} from '@/lib/__fixtures__/friendsServer';
import type { WorkbenchEventHandlers } from '@/lib/apiClient/types';
import { RouteSurfaceActiveContext } from '@/lib/routeSurfaceActivity';
import {
  DENIED_INSTANCE_CAPABILITIES,
  OWNER_INSTANCE_CAPABILITIES,
  type InstanceCapabilities,
} from '@/lib/sessionInfo';

const apiFetchMock = vi.hoisted(() => vi.fn<(path: string, init?: RequestInit) => Promise<Response>>());
vi.mock('@/lib/apiFetch', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/apiFetch')>();
  return {
    ...actual,
    apiFetch: (path: string, init?: RequestInit) => apiFetchMock(path, init),
  };
});

import { LETTERS_POST_DEADLINE_MS } from './lettersWire';
import { useFriends } from './useFriends';
import { useFriendsCount } from './useFriendsCount';

let activeEventHandlers: WorkbenchEventHandlers[] = [];
let connectEventsSpy: ReturnType<typeof vi.fn>;
let docVisibility: DocumentVisibilityState = 'visible';

function setDocVisibility(next: DocumentVisibilityState) {
  docVisibility = next;
  Object.defineProperty(document, 'visibilityState', {
    configurable: true,
    get: () => docVisibility,
  });
  document.dispatchEvent(new Event('visibilitychange'));
}

async function flushMicrotasks(rounds = 4) {
  for (let i = 0; i < rounds; i += 1) {
    await Promise.resolve();
  }
}

interface WrapperProps {
  letters?: boolean;
  capabilities?: InstanceCapabilities;
  routeActive?: boolean;
  children: ReactNode;
}

function createWrapper(defaults: Omit<WrapperProps, 'children'> = {}) {
  const api = {
    connectWorkbenchEvents: connectEventsSpy,
  } as unknown as ApiContextType;

  return function Wrapper({
    letters = defaults.letters ?? true,
    capabilities = defaults.capabilities ?? OWNER_INSTANCE_CAPABILITIES,
    routeActive = defaults.routeActive ?? true,
    children,
  }: WrapperProps) {
    return (
      <RouteSurfaceActiveContext.Provider value={routeActive}>
        <ApiContext.Provider value={api}>
          <InstanceAuthorizationContext.Provider
            value={{
              remote: false,
              instanceKind: 'personal',
              instanceRole: capabilities.is_instance_owner ? 'owner' : 'viewer',
              capabilities,
              letters,
            }}
          >
            {children}
          </InstanceAuthorizationContext.Provider>
        </ApiContext.Provider>
      </RouteSurfaceActiveContext.Provider>
    );
  };
}

beforeEach(() => {
  docVisibility = 'visible';
  Object.defineProperty(document, 'visibilityState', {
    configurable: true,
    get: () => docVisibility,
  });
  activeEventHandlers = [];
  connectEventsSpy = vi.fn((handlers: WorkbenchEventHandlers) => {
    activeEventHandlers.push(handlers);
    return () => {
      activeEventHandlers = activeEventHandlers.filter((h) => h !== handlers);
    };
  });
  apiFetchMock.mockReset();
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe('letters flag gate (useFriends & useFriendsCount)', () => {
  it('makes zero requests and opens zero subscriptions when letters is off or reader is non-owner', () => {
    const friendsOff = renderHook(() => useFriends(), {
      wrapper: createWrapper({ letters: false }),
    });
    expect(friendsOff.result.current.enabled).toBe(false);
    expect(friendsOff.result.current.loading).toBe(false);
    expect(friendsOff.result.current.friends).toEqual([]);

    const countOff = renderHook(() => useFriendsCount(), {
      wrapper: createWrapper({ letters: false }),
    });
    expect(countOff.result.current.enabled).toBe(false);
    expect(countOff.result.current.waiting).toBe(0);

    const viewer = renderHook(() => useFriends(), {
      wrapper: createWrapper({
        letters: true,
        capabilities: { ...DENIED_INSTANCE_CAPABILITIES, can_read_instance: true },
      }),
    });
    expect(viewer.result.current.enabled).toBe(false);
    expect(apiFetchMock).not.toHaveBeenCalled();
    expect(connectEventsSpy).not.toHaveBeenCalled();
  });
});

describe('useFriendsCount', () => {
  it('reads only /api/mail/friends/count, retains count on later/broken 200, gathers events, and hides on 403', async () => {
    vi.useFakeTimers();
    const server = createFakeFriendsServer({
      initial: FRIENDS_SCENE_FIXTURES.waitingRequestsAndProposal,
    });
    const requestedPaths: string[] = [];
    apiFetchMock.mockImplementation(async (path, init) => {
      requestedPaths.push(path);
      return (await server.handleRequest(path, init))!;
    });

    const { result } = renderHook(() => useFriendsCount(), {
      wrapper: createWrapper(),
    });
    expect(result.current.loading).toBe(true);

    await act(async () => {
      await flushMicrotasks();
    });
    expect(result.current.loaded).toBe(true);
    expect(result.current.waiting).toBe(3);
    expect(requestedPaths).toEqual(['/api/mail/friends/count']);

    // Transient `reason: "later"` keeps last known count = 3.
    server.setAvailable(false, 'later');
    await act(async () => {
      activeEventHandlers[0].onFriendsUpdated?.();
      vi.advanceTimersByTime(5_000);
      await flushMicrotasks();
    });
    expect(result.current.waiting).toBe(3);
    expect(result.current.available).toBe(true);

    // Broken 200 keeps last known count = 3.
    server.setAvailable(true);
    server.queueBroken200('count');
    await act(async () => {
      activeEventHandlers[0].onFriendsUpdated?.();
      vi.advanceTimersByTime(5_000);
      await flushMicrotasks();
    });
    expect(result.current.waiting).toBe(3);

    // `available: false, reason: "not_paired"` clears waiting to 0 and reports reason.
    server.setAvailable(false, 'not_paired');
    await act(async () => {
      activeEventHandlers[0].onFriendsUpdated?.();
      vi.advanceTimersByTime(5_000);
      await flushMicrotasks();
    });
    expect(result.current.available).toBe(false);
    expect(result.current.reason).toBe('not_paired');
    expect(result.current.waiting).toBe(0);

    // 403 on GET disables the hook completely.
    server.setRefusal('count', { error: 'forbidden' });
    await act(async () => {
      await result.current.refresh();
      await flushMicrotasks();
    });
    expect(result.current.enabled).toBe(false);
    expect(result.current.waiting).toBe(0);
  });
});

describe('useFriends', () => {
  it('loads big read, retains state on failure/later/broken 200, and drops older out-of-order GETs carrying stale data', async () => {
    vi.useFakeTimers();
    const server = createFakeFriendsServer({
      initial: FRIENDS_SCENE_FIXTURES.waitingRequestsAndProposal,
    });
    const deliveredBodies: Array<{ friends: unknown[]; requests: unknown[] }> = [];
    apiFetchMock.mockImplementation(async (path, init) => {
      const res = (await server.handleRequest(path, init))!;
      if (path === '/api/mail/friends' && res.status === 200) {
        const clone = res.clone();
        const parsed = await clone.json().catch(() => null);
        if (parsed && Array.isArray(parsed.friends) && Array.isArray(parsed.requests)) {
          deliveredBodies.push({ friends: parsed.friends, requests: parsed.requests });
        }
      }
      return res;
    });

    // Hold initial GET #1 AFTER it captures the older 1-friend / 2-request snapshot.
    const slowFirst = server.pauseNext('list');
    const { result } = renderHook(() => useFriends(), {
      wrapper: createWrapper(),
    });
    await slowFirst.entered;
    expect(result.current.loading).toBe(true);

    // Server updates while GET #1 is held; refresh #2 resolves first with the 3-friend / 0-request state.
    server.setState(FRIENDS_SCENE_FIXTURES.friendStates);
    await act(async () => {
      await result.current.refresh();
      await flushMicrotasks();
    });
    expect(result.current.friends).toHaveLength(3);
    expect(result.current.requests).toHaveLength(0);

    // Release stale GET #1: confirm it actually delivered the older 1-friend / 2-request payload
    // and that the hook dropped it instead of overwriting the newer 3-friend state.
    await act(async () => {
      slowFirst.release();
      await flushMicrotasks();
    });
    expect(deliveredBodies).toHaveLength(2);
    expect(deliveredBodies[0].friends).toHaveLength(3);
    expect(deliveredBodies[1].friends).toHaveLength(1);
    expect(deliveredBodies[1].requests).toHaveLength(2);
    expect(result.current.friends).toHaveLength(3);
    expect(result.current.requests).toHaveLength(0);

    // Later `reason: "later"` and broken 200 both keep the 3 loaded friends intact.
    server.setAvailable(false, 'later');
    await act(async () => {
      await result.current.refresh();
      await flushMicrotasks();
    });
    expect(result.current.friends).toHaveLength(3);
    expect(result.current.loadError).toBe(false);

    server.setAvailable(true);
    server.queueBroken200('list');
    await act(async () => {
      await result.current.refresh();
      await flushMicrotasks();
    });
    expect(result.current.friends).toHaveLength(3);
  });

  it('gathers mail.friends.updated and reconnect reads to at most 1 in 5s, never loses trailing event, skips while hidden, and reads once on return', async () => {
    vi.useFakeTimers();
    const server = createFakeFriendsServer({ initial: FRIENDS_SCENE_FIXTURES.empty });
    let getCount = 0;
    apiFetchMock.mockImplementation(async (path, init) => {
      if (path === '/api/mail/friends') getCount += 1;
      return (await server.handleRequest(path, init))!;
    });

    renderHook(() => useFriends(), { wrapper: createWrapper() });
    await act(async () => {
      await flushMicrotasks();
    });
    expect(getCount).toBe(1);

    // Rapid burst of events + reconnects inside 5s collapses into one trailing read at 5s.
    await act(async () => {
      vi.advanceTimersByTime(500);
      activeEventHandlers[0].onFriendsUpdated?.();
      vi.advanceTimersByTime(500);
      activeEventHandlers[0].onConnected?.();
      vi.advanceTimersByTime(500);
      activeEventHandlers[0].onFriendsUpdated?.();
      vi.advanceTimersByTime(3_499);
      await flushMicrotasks();
    });
    expect(getCount).toBe(1);

    await act(async () => {
      vi.advanceTimersByTime(1);
      await flushMicrotasks();
    });
    expect(getCount).toBe(2);

    // Zero reads while page is hidden, even after 20 seconds and multiple events.
    await act(async () => {
      setDocVisibility('hidden');
      activeEventHandlers[0].onFriendsUpdated?.();
      activeEventHandlers[0].onConnected?.();
      vi.advanceTimersByTime(20_000);
      await flushMicrotasks();
    });
    expect(getCount).toBe(2);

    // One read immediately when page returns to visible.
    await act(async () => {
      setDocVisibility('visible');
      await flushMicrotasks();
    });
    expect(getCount).toBe(3);
  });

  it('exercises add + 409 confirm + held_back, answerRequest, answerProposal + confirm, withdraw, again + confirm, remove offline, and single-flight double-tap deduplication', async () => {
    const server = createFakeFriendsServer({
      initial: FRIENDS_SCENE_FIXTURES.waitingRequestsAndProposal,
      keyChangedByTarget: {
        'team@cedar': '2026-12-22T00:00:00Z',
        'desk@atlas': '2026-12-23T00:00:00Z',
      },
      unknownAvibes: ['nowhere'],
    });
    const postCounts: Record<string, number> = {};
    apiFetchMock.mockImplementation(async (path, init) => {
      if (init?.method === 'POST') {
        postCounts[path] = (postCounts[path] ?? 0) + 1;
      }
      return (await server.handleRequest(path, init))!;
    });

    const { result } = renderHook(() => useFriends(), { wrapper: createWrapper() });
    await act(async () => {
      await flushMicrotasks();
    });

    // 1. Add with refusal codes: invalid_address, invalid_request (note >100 or newline), self, unknown_avibe, limit {retry_after}, confirm -> confirmed: true.
    let res = await act(() => result.current.addFriend({ address: 'not-an-address' }));
    expect(res).toEqual({ ok: false, refusal: { error: 'invalid_address' } });

    res = await act(() => result.current.addFriend({ address: 'team@cedar', note: 'a'.repeat(101) }));
    expect(res).toEqual({ ok: false, refusal: { error: 'invalid_request' } });

    res = await act(() => result.current.addFriend({ address: 'team@cedar', note: 'line1\nline2' }));
    expect(res).toEqual({ ok: false, refusal: { error: 'invalid_request' } });

    res = await act(() => result.current.addFriend({ address: 'helper@studio' }));
    expect(res).toEqual({ ok: false, refusal: { error: 'self' } });

    res = await act(() => result.current.addFriend({ address: 'hi@nowhere' }));
    expect(res).toEqual({ ok: false, refusal: { error: 'unknown_avibe' } });

    server.queueRefusal('add', { error: 'limit', retry_after: 3600 });
    res = await act(() => result.current.addFriend({ address: 'team@cedar' }));
    expect(res).toEqual({ ok: false, refusal: { error: 'limit', retry_after: 3600 } });

    res = await act(() => result.current.addFriend({ address: 'team@cedar', note: 'Hi' }));
    expect(res).toEqual({
      ok: false,
      refusal: { error: 'confirm', key_changed_on: '2026-12-22T00:00:00Z' },
    });

    // With cannot_check=true, confirmed add succeeds with state `held_back` (no refusal).
    server.setCannotCheck(true);
    // Pause add to prove double-tap sends strictly ONE POST.
    const heldAdd = server.pauseNext('add');
    let addPromise1!: ReturnType<typeof result.current.addFriend>;
    let addPromise2!: ReturnType<typeof result.current.addFriend>;
    act(() => {
      addPromise1 = result.current.addFriend({ address: 'team@cedar', note: 'Hi', confirmed: true });
      addPromise2 = result.current.addFriend({ address: 'team@cedar', note: 'Hi', confirmed: true });
    });
    await heldAdd.entered;
    expect(result.current.adding).toBe(true);
    const addCountBeforeRelease = postCounts['/api/mail/friends/add'];
    await act(async () => {
      heldAdd.release();
      const [r1, r2] = await Promise.all([addPromise1, addPromise2]);
      expect(r1.ok).toBe(true);
      expect(r2).toEqual(r1);
      if (r1.ok) expect(r1.data.state).toBe('held_back');
      await flushMicrotasks();
    });
    expect(postCounts['/api/mail/friends/add']).toBe(addCountBeforeRelease);
    expect(result.current.adding).toBe(false);
    expect(result.current.cannotCheck).toBe(true);
    const heldSentId = result.current.sent[0].id;

    // 2. Remove existing friend works at once even when `cannot_check` is true.
    const removeRes = await act(() => result.current.removeFriend('fr_existing_1'));
    expect(removeRes).toEqual({ ok: true });
    expect(result.current.friends.find((f) => f.id === 'fr_existing_1')).toBeUndefined();

    // 3. Answer request (agree -> becomes friend; dismiss -> removed).
    server.setCannotCheck(false);
    const agreeReqRes = await act(() => result.current.answerRequest({ id: 'req_1', answer: 'agree' }));
    expect(agreeReqRes.ok).toBe(true);
    if (agreeReqRes.ok) expect(agreeReqRes.data.kind).toBe('friend');
    expect(result.current.friends.some((f) => f.address === 'books@nimbus')).toBe(true);

    const dismissReqRes = await act(() => result.current.answerRequest({ id: 'req_2', answer: 'dismiss' }));
    expect(dismissReqRes).toEqual({ ok: true, data: { kind: 'empty' } });
    expect(result.current.requests).toHaveLength(0);

    // 4. Answer proposal (agree -> 409 confirm, then confirmed: true -> sent entry).
    const propConfirm = await act(() => result.current.answerProposal({ id: 'prop_1', answer: 'agree' }));
    expect(propConfirm).toEqual({
      ok: false,
      refusal: { error: 'confirm', key_changed_on: '2026-12-23T00:00:00Z' },
    });
    const propOk = await act(() =>
      result.current.answerProposal({ id: 'prop_1', answer: 'agree', confirmed: true }),
    );
    expect(propOk.ok).toBe(true);
    if (propOk.ok) expect(propOk.data.kind).toBe('sent');
    expect(result.current.proposals).toHaveLength(0);

    // 5. `again` on a no_answer sent entry (with confirm), then `withdraw`.
    server.setState({
      sent: server.getState().sent.map((s) => (s.id === heldSentId ? { ...s, state: 'no_answer' } : s)),
    });
    const againConfirm = await act(() => result.current.againSent({ id: heldSentId }));
    expect(againConfirm).toEqual({
      ok: false,
      refusal: { error: 'confirm', key_changed_on: '2026-12-22T00:00:00Z' },
    });
    const againOk = await act(() => result.current.againSent({ id: heldSentId, confirmed: true }));
    expect(againOk.ok).toBe(true);
    if (againOk.ok) expect(againOk.data.state).toBe('waiting');

    const withdrawOk = await act(() => result.current.withdrawSent(heldSentId));
    expect(withdrawOk).toEqual({ ok: true });
    expect(result.current.sent.find((s) => s.id === heldSentId)).toBeUndefined();
  });

  it('handles two windows acting concurrently (409 changed + unknown refetch) and stops follow-up reads if letters flips false during a pending POST', async () => {
    const server = createFakeFriendsServer({
      initial: FRIENDS_SCENE_FIXTURES.waitingRequestsAndProposal,
    });
    let getCount = 0;
    apiFetchMock.mockImplementation(async (path, init) => {
      if (path === '/api/mail/friends') getCount += 1;
      return (await server.handleRequest(path, init))!;
    });

    let lettersFlag = true;
    const api = { connectWorkbenchEvents: connectEventsSpy } as unknown as ApiContextType;
    const { result, rerender } = renderHook(() => useFriends(), {
      wrapper: ({ children }: { children: ReactNode }) => (
        <RouteSurfaceActiveContext.Provider value>
          <ApiContext.Provider value={api}>
            <InstanceAuthorizationContext.Provider
              value={{
                remote: false,
                instanceKind: 'personal',
                instanceRole: 'owner',
                capabilities: OWNER_INSTANCE_CAPABILITIES,
                letters: lettersFlag,
              }}
            >
              {children}
            </InstanceAuthorizationContext.Provider>
          </ApiContext.Provider>
        </RouteSurfaceActiveContext.Provider>
      ),
    });

    await act(async () => {
      await flushMicrotasks();
    });
    expect(result.current.requests).toHaveLength(2);

    // Window 2 silently agrees to `req_1`; Window 1 tries to dismiss `req_1` -> 409 changed + re-reads!
    await server.client.answerRequest({ id: 'req_1', answer: 'agree' });
    const getsBeforeChanged = getCount;
    const staleRes = await act(async () => {
      const r = await result.current.answerRequest({ id: 'req_1', answer: 'dismiss' });
      await flushMicrotasks();
      return r;
    });
    expect(staleRes).toEqual({ ok: false, refusal: { error: 'changed' } });
    expect(getCount).toBeGreaterThan(getsBeforeChanged);
    expect(result.current.friends.some((f) => f.address === 'books@nimbus')).toBe(true);

    // Unrecognized refusal (`unknown`) also triggers a re-read.
    const getsBeforeUnknown = getCount;
    server.queueRefusal('withdraw', { error: 'unknown' });
    const unkRes = await act(async () => {
      const r = await result.current.withdrawSent('any_id');
      await flushMicrotasks();
      return r;
    });
    expect(unkRes).toEqual({ ok: false, refusal: { error: 'unknown' } });
    expect(getCount).toBeGreaterThan(getsBeforeUnknown);

    // Start a held POST, then flip `letters` false before it finishes: zero follow-up GETs.
    const heldRemove = server.pauseNext('remove');
    let pendingRemove!: ReturnType<typeof result.current.removeFriend>;
    act(() => {
      pendingRemove = result.current.removeFriend('fr_existing_1');
    });
    await heldRemove.entered;

    lettersFlag = false;
    rerender();
    expect(result.current.enabled).toBe(false);
    const getsBeforeSettle = getCount;

    await act(async () => {
      heldRemove.release();
      await pendingRemove;
      await flushMicrotasks();
    });
    expect(getCount).toBe(getsBeforeSettle);
    expect(result.current.enabled).toBe(false);
  });

  it('defers initial read while hidden, surfaces 403 POST without hiding when GET stays valid, and synchronizes two mounted windows via fake server events', async () => {
    vi.useFakeTimers();
    const server = createFakeFriendsServer({
      initial: FRIENDS_SCENE_FIXTURES.waitingRequestsAndProposal,
    });
    const unsubscribe = server.subscribe(() => {
      for (const h of activeEventHandlers) h.onFriendsUpdated?.();
    });
    let listGets = 0;
    apiFetchMock.mockImplementation(async (path, init) => {
      if (path === '/api/mail/friends') listGets += 1;
      return (await server.handleRequest(path, init))!;
    });

    // 1. Mounting while hidden makes zero requests until returning to visible.
    setDocVisibility('hidden');
    const winA = renderHook(() => useFriends(), { wrapper: createWrapper() });
    await act(async () => {
      vi.advanceTimersByTime(10_000);
      await flushMicrotasks();
    });
    expect(listGets).toBe(0);

    await act(async () => {
      setDocVisibility('visible');
      await flushMicrotasks();
    });
    expect(listGets).toBe(1);
    expect(winA.result.current.requests).toHaveLength(2);

    // 2. Mount Window B (big read) and a count row; Window B agrees to `req_1` -> Window A + count converge IMMEDIATELY (P2-1, zero 5s lag).
    const winB = renderHook(() => useFriends(), { wrapper: createWrapper() });
    const countHook = renderHook(() => useFriendsCount(), { wrapper: createWrapper() });
    await act(async () => {
      await flushMicrotasks();
    });
    expect(countHook.result.current.waiting).toBe(3);

    await act(async () => {
      const agreed = await winB.result.current.answerRequest({ id: 'req_1', answer: 'agree' });
      expect(agreed.ok).toBe(true);
      await flushMicrotasks();
    });
    expect(winA.result.current.friends.some((f) => f.address === 'books@nimbus')).toBe(true);
    expect(countHook.result.current.waiting).toBe(2);

    // 3. A 403 on POST surfaces `forbidden` + refetches GET, keeping `enabled: true` while GET succeeds.
    server.queueRefusal('remove', { error: 'forbidden' });
    const post403 = await act(async () => {
      const r = await winA.result.current.removeFriend('fr_existing_1');
      await flushMicrotasks();
      return r;
    });
    expect(post403).toEqual({ ok: false, refusal: { error: 'forbidden' } });
    expect(winA.result.current.enabled).toBe(true);

    // 4. Design-frame fixture helper exports both `/api/mail/friends` and `/api/mail/friends/count`.
    const designApi = server.toDesignApiFixtures();
    expect(designApi['/api/mail/friends/count']).toEqual({ available: true, waiting: 2 });
    expect((designApi['/api/mail/friends'] as { friends: unknown[] }).friends.length).toBeGreaterThanOrEqual(2);

    unsubscribe();
  });

  it('sends distinct addresses separately, serializes distinct actions on one id in tap order (again before withdraw), and keeps marks pending across both (P1)', async () => {
    const server = createFakeFriendsServer({
      initial: FRIENDS_SCENE_FIXTURES.sentStates,
    });
    const order: string[] = [];
    apiFetchMock.mockImplementation(async (path, init) => {
      if (init?.method === 'POST') order.push(`${path}:${String(init.body ?? '')}`);
      return (await server.handleRequest(path, init))!;
    });

    const { result } = renderHook(() => useFriends(), { wrapper: createWrapper() });
    await act(async () => {
      await flushMicrotasks();
    });

    // 1. Two different addresses added back-to-back both send their own POSTs.
    const heldFirstAdd = server.pauseNext('add');
    let add1!: ReturnType<typeof result.current.addFriend>;
    let add2!: ReturnType<typeof result.current.addFriend>;
    act(() => {
      add1 = result.current.addFriend({ address: 'one@oak' });
      add2 = result.current.addFriend({ address: 'two@pine' });
    });
    await heldFirstAdd.entered;
    expect(result.current.adding).toBe(true);

    await act(async () => {
      const r2 = await add2;
      expect(r2.ok).toBe(true);
      if (r2.ok) expect(r2.data.address).toBe('two@pine');
      // Still adding while first add is held.
      expect(result.current.adding).toBe(true);
      heldFirstAdd.release();
      const r1 = await add1;
      expect(r1.ok).toBe(true);
      if (r1.ok) expect(r1.data.address).toBe('one@oak');
      await flushMicrotasks();
    });
    expect(result.current.adding).toBe(false);
    expect(result.current.sent.some((s) => s.address === 'one@oak')).toBe(true);
    expect(result.current.sent.some((s) => s.address === 'two@pine')).toBe(true);

    // 2. `again` followed by `withdraw` on the same `id`: `withdraw` waits for `again`, never overtaking.
    order.length = 0;
    const heldAgain = server.pauseNext('again');
    let againP!: ReturnType<typeof result.current.againSent>;
    let withdrawP!: ReturnType<typeof result.current.withdrawSent>;
    act(() => {
      againP = result.current.againSent({ id: 'sent_no_answer' });
      withdrawP = result.current.withdrawSent('sent_no_answer');
    });
    await heldAgain.entered;
    await flushMicrotasks();
    expect(result.current.isPending('sent_no_answer')).toBe(true);
    // Withdraw MUST NOT have been dispatched yet while `again` is still in flight.
    expect(order).toEqual(['/api/mail/friends/again:{"id":"sent_no_answer"}']);

    await act(async () => {
      heldAgain.release();
      const [rAgain, rWithdraw] = await Promise.all([againP, withdrawP]);
      expect(rAgain.ok).toBe(true);
      expect(rWithdraw).toEqual({ ok: true });
      await flushMicrotasks();
    });
    expect(order).toEqual([
      '/api/mail/friends/again:{"id":"sent_no_answer"}',
      '/api/mail/friends/withdraw:{"id":"sent_no_answer"}',
    ]);
    expect(result.current.isPending('sent_no_answer')).toBe(false);
    expect(result.current.sent.find((s) => s.id === 'sent_no_answer')).toBeUndefined();
  });

  it('does not invent an empty loaded list if an action runs before the first good read (P2-2) and retries failed/later reads at most 3 times (P2-3)', async () => {
    vi.useFakeTimers();
    const server = createFakeFriendsServer({
      initial: FRIENDS_SCENE_FIXTURES.friendStates,
    });
    let getCount = 0;
    apiFetchMock.mockImplementation(async (path, init) => {
      if (path === '/api/mail/friends') getCount += 1;
      return (await server.handleRequest(path, init))!;
    });

    // 1. P2-2: Initial GET fails with `later`; addFriend succeeds; follow-up GET still fails with `later`.
    server.setRefusal('list', { error: 'later' });
    const { result } = renderHook(() => useFriends(), { wrapper: createWrapper() });
    await act(async () => {
      await flushMicrotasks();
    });
    expect(result.current.loaded).toBe(false);
    expect(result.current.loadError).toBe(true);

    const added = await act(async () => {
      const r = await result.current.addFriend({ address: 'new@cedar' });
      await flushMicrotasks();
      return r;
    });
    expect(added.ok).toBe(true);
    // Still NOT falsely loaded with an invented empty `friends: []` list!
    expect(result.current.loaded).toBe(false);
    expect(result.current.loadError).toBe(true);

    // 2. P2-3: After a failed/later read, retries up to 3 times (every 5s), then stops until next event.
    // Recover initial load first so we test event-triggered `later` retries cleanly.
    server.setRefusal('list', null);
    await act(async () => {
      await result.current.refresh();
      await flushMicrotasks();
    });
    expect(result.current.loaded).toBe(true);
    expect(result.current.friends).toHaveLength(3);

    server.setAvailable(false, 'later');
    const baseGets = getCount;
    await act(async () => {
      activeEventHandlers[0].onFriendsUpdated?.();
      // 1 event read + 3 retries = 4 reads over 20s; advancing 60s more must NOT read again.
      for (let step = 0; step < 16; step += 1) {
        vi.advanceTimersByTime(5_000);
        await flushMicrotasks();
      }
    });
    expect(getCount - baseGets).toBe(4);
    expect(result.current.friends).toHaveLength(3);

    // Next event resets retry budget and picks up recovered data.
    server.setAvailable(true);
    server.setState({ friends: FRIENDS_SCENE_FIXTURES.waitingRequestsAndProposal.friends });
    await act(async () => {
      activeEventHandlers[0].onFriendsUpdated?.();
      vi.advanceTimersByTime(5_000);
      await flushMicrotasks();
    });
    expect(getCount - baseGets).toBe(5);
    expect(result.current.friends).toHaveLength(1);
  });

  it('sends queued actions and notifies sibling hooks immediately even after the acting view unmounts (P1)', async () => {
    vi.useFakeTimers();
    const server = createFakeFriendsServer({
      initial: {
        ...FRIENDS_SCENE_FIXTURES.sentStates,
        friends: FRIENDS_SCENE_FIXTURES.waitingRequestsAndProposal.friends,
      },
    });
    const calls: string[] = [];
    apiFetchMock.mockImplementation(async (path, init) => {
      if (init?.method === 'POST') calls.push(path);
      return (await server.handleRequest(path, init))!;
    });

    // Sibling list stays mounted while card view acts and unmounts.
    const listHook = renderHook(() => useFriends(), { wrapper: createWrapper() });
    const cardHook = renderHook(() => useFriends(), { wrapper: createWrapper() });
    await act(async () => {
      await flushMicrotasks();
    });
    expect(listHook.result.current.sent.find((s) => s.id === 'sent_no_answer')).toBeTruthy();

    // 1. Hold `againSent`, queue `withdrawSent`, then unmount cardHook before `againSent` settles.
    const heldAgain = server.pauseNext('again');
    let againPromise!: ReturnType<typeof cardHook.result.current.againSent>;
    let withdrawPromise!: ReturnType<typeof cardHook.result.current.withdrawSent>;
    act(() => {
      againPromise = cardHook.result.current.againSent({ id: 'sent_no_answer' });
      withdrawPromise = cardHook.result.current.withdrawSent('sent_no_answer');
    });
    await heldAgain.entered;
    cardHook.unmount();

    // Releasing `againSent` MUST still send queued `withdrawSent` and refresh the mounted list immediately (no 5s wait).
    await act(async () => {
      heldAgain.release();
      const [r1, r2] = await Promise.all([againPromise, withdrawPromise]);
      expect(r1.ok).toBe(true);
      expect(r2.ok).toBe(true);
      await flushMicrotasks(8);
    });
    expect(calls).toEqual(['/api/mail/friends/again', '/api/mail/friends/withdraw']);
    expect(listHook.result.current.sent.find((s) => s.id === 'sent_no_answer')).toBeUndefined();

    // 2. Removing a friend on a card and leaving at once refreshes the list behind it immediately.
    const cardHook2 = renderHook(() => useFriends(), { wrapper: createWrapper() });
    await act(async () => {
      await flushMicrotasks();
    });
    const heldRemove = server.pauseNext('remove');
    let removePromise!: ReturnType<typeof cardHook2.result.current.removeFriend>;
    act(() => {
      removePromise = cardHook2.result.current.removeFriend('fr_existing_1');
    });
    await heldRemove.entered;
    cardHook2.unmount();

    await act(async () => {
      heldRemove.release();
      expect((await removePromise).ok).toBe(true);
      await flushMicrotasks(8);
    });
    expect(listHook.result.current.friends).toHaveLength(0);
  });

  it('times out a hanging POST at 30s as later, re-reads immediately, and unblocks queued actions (P2-5)', async () => {
    vi.useFakeTimers();
    const server = createFakeFriendsServer({
      initial: FRIENDS_SCENE_FIXTURES.sentStates,
    });
    let getCount = 0;
    const postCalls: string[] = [];
    apiFetchMock.mockImplementation(async (path, init) => {
      if (path === '/api/mail/friends') getCount += 1;
      if (init?.method === 'POST') postCalls.push(path);
      return (await server.handleRequest(path, init))!;
    });

    const { result } = renderHook(() => useFriends(), { wrapper: createWrapper() });
    await act(async () => {
      await flushMicrotasks();
    });
    const baseGets = getCount;

    // First POST hangs indefinitely; queue `withdrawSent` behind it on the same id.
    const hangingAgain = server.pauseNext('again');
    let againPromise!: ReturnType<typeof result.current.againSent>;
    let withdrawPromise!: ReturnType<typeof result.current.withdrawSent>;
    act(() => {
      againPromise = result.current.againSent({ id: 'sent_no_answer' });
      withdrawPromise = result.current.withdrawSent('sent_no_answer');
    });
    await hangingAgain.entered;
    expect(result.current.isPending('sent_no_answer')).toBe(true);
    expect(postCalls).toEqual(['/api/mail/friends/again']);

    // Advancing 30s times out `againSent` -> `later` + immediate re-read, then runs queued `withdrawSent`.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(LETTERS_POST_DEADLINE_MS);
      await flushMicrotasks(8);
    });
    expect(await againPromise).toEqual({ ok: false, refusal: { error: 'later' }, timedOut: true });
    expect(await withdrawPromise).toEqual({ ok: true });
    expect(postCalls).toEqual(['/api/mail/friends/again', '/api/mail/friends/withdraw']);
    expect(getCount).toBeGreaterThan(baseGets);
    expect(result.current.isPending('sent_no_answer')).toBe(false);
    expect(result.current.sent.find((s) => s.id === 'sent_no_answer')).toBeUndefined();
  });

  it('clears pending marks when letters flips off and ignores late completions from earlier lifecycles (P2-6)', async () => {
    const server = createFakeFriendsServer({
      initial: FRIENDS_SCENE_FIXTURES.waitingRequestsAndProposal,
    });
    apiFetchMock.mockImplementation(async (path, init) => (await server.handleRequest(path, init))!);

    let lettersFlag = true;
    const { result, rerender } = renderHook(() => useFriends(), {
      wrapper: ({ children }: { children: ReactNode }) => (
        <InstanceAuthorizationContext.Provider
          value={{
            remote: false,
            instanceKind: 'personal',
            instanceRole: 'owner',
            capabilities: OWNER_INSTANCE_CAPABILITIES,
            letters: lettersFlag,
          }}
        >
          <ApiContext.Provider value={{ connectWorkbenchEvents: connectEventsSpy } as unknown as ApiContextType}>
            <RouteSurfaceActiveContext.Provider value={true}>
              {children}
            </RouteSurfaceActiveContext.Provider>
          </ApiContext.Provider>
        </InstanceAuthorizationContext.Provider>
      ),
    });
    await act(async () => {
      await flushMicrotasks();
    });

    // Start an action in lifecycle 0, then flip `letters` off and back on while it is still pending.
    const heldOld = server.pauseNext('answer');
    let oldPromise!: ReturnType<typeof result.current.answerRequest>;
    act(() => {
      oldPromise = result.current.answerRequest({ id: 'req_1', answer: 'agree' });
    });
    await heldOld.entered;
    expect(result.current.isPending('req_1')).toBe(true);

    lettersFlag = false;
    rerender();
    expect(result.current.isPending('req_1')).toBe(false);

    lettersFlag = true;
    rerender();
    await act(async () => {
      await flushMicrotasks();
    });
    // Mark MUST stay cleared when `letters` comes back on!
    expect(result.current.isPending('req_1')).toBe(false);

    // Start a NEW action in lifecycle 1 on the same id; settling lifecycle 0 MUST NOT clear lifecycle 1's mark.
    const heldNew = server.pauseNext('answer');
    let newPromise!: ReturnType<typeof result.current.answerRequest>;
    act(() => {
      newPromise = result.current.answerRequest({ id: 'req_1', answer: 'dismiss' });
    });
    await heldNew.entered;
    expect(result.current.isPending('req_1')).toBe(true);

    await act(async () => {
      heldOld.release();
      await oldPromise;
      await flushMicrotasks();
    });
    expect(result.current.isPending('req_1')).toBe(true);

    await act(async () => {
      heldNew.release();
      await newPromise;
      await flushMicrotasks();
    });
    expect(result.current.isPending('req_1')).toBe(false);
  });

  it('supports second-reading find, add with name, edit, request block, and unblock', async () => {
    const server = createFakeFriendsServer({
      initial: FRIENDS_SCENE_FIXTURES.waitingRequestsAndProposal,
      sameOwnerByAvibe: { studio2: true, harbor: false, mystery: null },
      unknownAvibes: ['nowhere'],
    });
    apiFetchMock.mockImplementation(async (path, init) => (await server.handleRequest(path, init))!);

    const { result } = renderHook(() => useFriends(), { wrapper: createWrapper() });
    await act(async () => {
      await flushMicrotasks();
    });

    // 1. findFriend returns found (with same_owner true/false/null), known, self, and refusals.
    expect(await result.current.findFriend('qa@studio2')).toEqual({
      ok: true,
      data: { result: 'found', avibe: 'studio2', same_owner: true },
    });
    expect(await result.current.findFriend('qa@mystery')).toEqual({
      ok: true,
      data: { result: 'found', avibe: 'mystery', same_owner: null },
    });
    expect(await result.current.findFriend('ops@harbor')).toEqual({
      ok: true,
      data: { result: 'known', kind: 'friend', id: 'fr_existing_1', name: null },
    });
    expect(await result.current.findFriend('main@studio')).toEqual({
      ok: true,
      data: { result: 'self' },
    });
    expect(await result.current.findFriend('hi@nowhere')).toEqual({
      ok: false,
      refusal: { error: 'unknown_avibe' },
    });

    server.setOwnMailboxOpen(false);
    expect(await result.current.findFriend('qa@studio2')).toEqual({
      ok: false,
      refusal: { error: 'no_own_mailbox' },
    });
    server.setOwnMailboxOpen(true);

    // 2. editFriend updates name and remark, and empty clears them.
    const edited = await act(() =>
      result.current.editFriend({ id: 'fr_existing_1', name: 'Harbor Ops', remark: 'On-call' }),
    );
    expect(edited.ok).toBe(true);
    expect(result.current.friends[0]).toMatchObject({
      name: 'Harbor Ops',
      named: true,
      remark: 'On-call',
    });

    // 3. block request moves it to blocked[], then unblock removes it.
    const blocked = await act(() =>
      result.current.answerRequest({ id: 'req_1', answer: 'block' }),
    );
    expect(blocked.ok).toBe(true);
    expect(result.current.requests.some((r) => r.id === 'req_1')).toBe(false);
    expect(result.current.blocked).toHaveLength(1);
    const blockedId = result.current.blocked[0].id;
    expect(await result.current.findFriend('books@nimbus')).toEqual({
      ok: true,
      data: { result: 'known', kind: 'blocked', id: blockedId, name: 'Nimbus Billing' },
    });

    const unblocked = await act(() => result.current.unblockFriend(blockedId));
    expect(unblocked).toEqual({ ok: true });
    expect(result.current.blocked).toHaveLength(0);
  });

  it('preserves existing with/last history when edit responds without history and follow-up GET fails (#10)', async () => {
    const server = createFakeFriendsServer({
      initial: {
        friends: [
          {
            id: 'fr_hist',
            avibe: 'harbor',
            address: 'qa@harbor',
            name: 'Harbor QA',
            named: true,
            remark: null,
            since: '2026-12-10T09:00:00Z',
            key_since: '2026-12-10',
            added_by: { kind: 'owner', bot: null },
            state: 'friend',
            key_changed: null,
            same_owner: false,
            same_owner_claim: false,
            with: [{ bot: 'product', name: '产品伙伴', letters: 7, last: '2026-12-24T14:55:00Z' }],
            last: '2026-12-24T14:55:00Z',
          },
        ],
      },
    });
    apiFetchMock.mockImplementation(async (path, init) => {
      if (path === '/api/mail/friends/edit') {
        const res = (await server.handleRequest(path, init))!;
        const body = (await res.json()) as Record<string, unknown>;
        // Simulate real server `core/mail_friend_settings.py:118-119`: edit omits history.
        return new Response(JSON.stringify({ ...body, with: [], last: null }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return (await server.handleRequest(path, init))!;
    });

    const { result } = renderHook(() => useFriends(), { wrapper: createWrapper() });
    await act(async () => {
      await flushMicrotasks();
    });
    expect(result.current.friends[0].with).toHaveLength(1);

    // Make the post-edit background refresh fail with `later` so only the optimistic merge survives.
    server.setRefusal('list', { error: 'later' });
    const edited = await act(() =>
      result.current.editFriend({ id: 'fr_hist', name: 'Harbor Release QA', remark: 'Checked' }),
    );
    expect(edited.ok).toBe(true);
    expect(result.current.friends[0]).toMatchObject({
      name: 'Harbor Release QA',
      last: '2026-12-24T14:55:00Z',
      with: [{ bot: 'product', name: '产品伙伴', letters: 7, last: '2026-12-24T14:55:00Z' }],
    });
  });
});
