/* @vitest-environment jsdom */

import { cleanup, render } from '@testing-library/react';
import { useEffect } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const showToast = vi.hoisted(() => vi.fn());
const localStore = vi.hoisted(() => ({
  beginLocalStoreRead: vi.fn(),
  forgetLocalStoreSession: vi.fn(async () => {}),
  applyLocalStoreSessionActivity: vi.fn(),
  noteLocalStoreStreamGap: vi.fn(),
  noteLocalStoreStreamState: vi.fn(),
  recordLocalStorePage: vi.fn(async () => {}),
  recordLocalStoreSession: vi.fn(async () => {}),
  recordLocalStoreStreamRow: vi.fn(async () => {}),
  wipeLocalStore: vi.fn(async () => {}),
}));

vi.mock('../lib/workbenchEventSource', () => ({
  createWorkbenchEventSource: (url: string) => new EventSource(url),
}));
vi.mock('../lib/localStore', () => localStore);
vi.mock('./ToastContext', () => ({ useToast: () => ({ showToast }) }));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

import { onPageReactivated } from '../lib/pageActivity';
import {
  WORKBENCH_EVENT_HEARTBEAT_FALLBACK_MS,
  WORKBENCH_EVENT_PING_COOLDOWN_MS,
  WORKBENCH_EVENT_RETRY_INITIAL_MS,
  WORKBENCH_EVENT_WAKE_PROOF_MS,
  WORKBENCH_EVENT_WAKE_PROOF_RETRY_MS,
  WORKBENCH_EVENT_WAKE_PROOF_TOTAL_MS,
  workbenchEventStaleAfterMs,
} from '../lib/workbenchEventConnection';
import { ApiProvider, useApi } from './ApiContext';

const STALE_AFTER_MS = workbenchEventStaleAfterMs(WORKBENCH_EVENT_HEARTBEAT_FALLBACK_MS);

class FakeEventSource {
  static readonly OPEN = 1;
  static instances: FakeEventSource[] = [];

  readyState = FakeEventSource.OPEN;
  closed = false;
  pings = 0;
  pingEnabled = true;
  onerror: ((event: Event) => void) | null = null;
  private readonly listeners = new Map<string, Set<(event: MessageEvent) => void>>();

  constructor(readonly url: string) {
    FakeEventSource.instances.push(this);
  }

  ping(): boolean {
    if (!this.pingEnabled || this.closed || this.readyState !== FakeEventSource.OPEN) return false;
    this.pings += 1;
    return true;
  }

  addEventListener(type: string, listener: (event: MessageEvent) => void): void {
    const bucket = this.listeners.get(type) ?? new Set();
    bucket.add(listener);
    this.listeners.set(type, bucket);
  }

  removeEventListener(type: string, listener: (event: MessageEvent) => void): void {
    this.listeners.get(type)?.delete(listener);
  }

  close(): void {
    this.closed = true;
    this.readyState = 2;
  }

  emit(type: string, data: unknown): void {
    const event = { data: JSON.stringify(data) } as MessageEvent;
    for (const listener of [...(this.listeners.get(type) ?? [])]) listener(event);
  }

  static latest(): FakeEventSource {
    const source = FakeEventSource.instances.at(-1);
    if (!source) throw new Error('no EventSource was opened');
    return source;
  }
}

const emitHandshake = (subId: number, options?: { ping?: boolean }) => {
  FakeEventSource.latest().emit('connected', {
    sub_id: subId,
    interval_ms: WORKBENCH_EVENT_HEARTBEAT_FALLBACK_MS,
    ...(options?.ping ? { ping: true } : {}),
  });
};

const emitControllerLeg = (connected: boolean) => {
  FakeEventSource.latest().emit('workbench.events.bridge.status', {
    type: 'workbench.events.bridge.status',
    data: { connected },
  });
};

const emitHeartbeat = () => {
  FakeEventSource.latest().emit('heartbeat', {
    interval_ms: WORKBENCH_EVENT_HEARTBEAT_FALLBACK_MS,
  });
};

const setVisibility = (state: 'visible' | 'hidden') => {
  Object.defineProperty(document, 'visibilityState', { configurable: true, value: state });
  document.dispatchEvent(new Event('visibilitychange'));
};

describe('ApiProvider foreground wake coalescing and in-flight GET dedup', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    document.hasFocus = () => true;
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    FakeEventSource.instances = [];
    vi.stubGlobal('EventSource', FakeEventSource);
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => Response.json({ ok: true, sessions: [], unread_by_session: {}, requests: [] })),
    );
  });

  afterEach(() => {
    cleanup();
    Reflect.deleteProperty(document, 'hasFocus');
    vi.unstubAllGlobals();
    vi.useRealTimers();
    vi.clearAllMocks();
  });

  it('coalesces a visibilitychange + focus + pageshow + online wake burst into one catch-up without recycling a live fresh stream', async () => {
    const onConnected = vi.fn();
    const pendingResolvers: Array<() => void> = [];
    const fetchMock = vi.fn(
      () => new Promise<Response>((resolve) => {
        pendingResolvers.push(() =>
          resolve(Response.json({ ok: true, sessions: [], unread_by_session: {}, requests: [] })),
        );
      }),
    );
    vi.stubGlobal('fetch', fetchMock);

    const MultiSurface = () => {
      const api = useApi();
      // Simulates overlapping onPageReactivated + onConnected callers across surfaces.
      useEffect(() => {
        const stopReactivation = onPageReactivated(() => {
          void api.listInbox({ platform: 'avibe', limit: 30, cache: false, handleError: false });
          void api.getVaultRequests({ status: 'pending' }, { cache: false, handleError: false });
          void api.getTurnState('ses_1', { handleError: false });
        });
        const stopEvents = api.connectWorkbenchEvents({
          onConnected: () => {
            onConnected();
            void api.listInbox({ platform: 'avibe', limit: 30, cache: false, handleError: false });
            void api.getVaultRequests({ status: 'pending' }, { cache: false, handleError: false });
            void api.getTurnState('ses_1', { handleError: false });
          },
        });
        return () => {
          stopReactivation();
          stopEvents();
        };
      }, [api]);
      return null;
    };

    render(<ApiProvider><MultiSurface /></ApiProvider>);
    // Stream handshook 3s ago with declared cadence, before first heartbeat (15s).
    emitHandshake(1);
    emitControllerLeg(true);
    pendingResolvers.splice(0).forEach((fn) => fn());
    await vi.advanceTimersByTimeAsync(3_000);
    fetchMock.mockClear();
    onConnected.mockClear();

    // Brief 400ms tab switch + full mobile wake burst in the same tick.
    setVisibility('hidden');
    window.dispatchEvent(new Event('blur'));
    await vi.advanceTimersByTimeAsync(400);

    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    document.dispatchEvent(new Event('visibilitychange'));
    window.dispatchEvent(new Event('focus'));
    window.dispatchEvent(new Event('online'));
    window.dispatchEvent(new Event('pageshow'));

    // One catch-up wave, no forced stream recycle, and one HTTP GET per unique URL.
    expect(onConnected).toHaveBeenCalledTimes(1);
    expect(FakeEventSource.instances).toHaveLength(1);
    expect(FakeEventSource.latest().closed).toBe(false);

    const requestedUrls = fetchMock.mock.calls
      .map(([input]) => String(input))
      .filter((url) => url !== '/api/asr/status');
    expect(requestedUrls.sort()).toEqual([
      '/api/inbox?platform=avibe&limit=30',
      '/api/sessions/ses_1/turn-state',
      '/api/vault/requests?status=pending',
    ]);

    pendingResolvers.splice(0).forEach((fn) => fn());
    await vi.advanceTimersByTimeAsync(0);
  });

  it('coalesces the wake burst even when online fires before visibilitychange in the same tick', () => {
    const onConnected = vi.fn();
    const Subscriber = () => {
      const api = useApi();
      useEffect(() => api.connectWorkbenchEvents({ onConnected }), [api]);
      return null;
    };

    render(<ApiProvider><Subscriber /></ApiProvider>);
    emitHandshake(1);
    emitControllerLeg(true);
    onConnected.mockClear();

    setVisibility('hidden');
    vi.advanceTimersByTime(400);

    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    window.dispatchEvent(new Event('online'));
    document.dispatchEvent(new Event('visibilitychange'));
    window.dispatchEvent(new Event('focus'));
    window.dispatchEvent(new Event('pageshow'));

    expect(onConnected).toHaveBeenCalledTimes(1);
    expect(FakeEventSource.instances).toHaveLength(1);
  });

  it('still refreshes on online when visibilitychange was covered by a heartbeat', () => {
    const onConnected = vi.fn();
    const Subscriber = () => {
      const api = useApi();
      useEffect(() => api.connectWorkbenchEvents({ onConnected }), [api]);
      return null;
    };

    render(<ApiProvider><Subscriber /></ApiProvider>);
    emitHandshake(1);
    emitControllerLeg(true);
    emitHeartbeat();
    onConnected.mockClear();

    setVisibility('hidden');
    vi.advanceTimersByTime(1_000);
    emitHeartbeat();

    // Heartbeat covered the visibility gap, so visibilitychange skips catch-up;
    // online in the same tick must still trigger the undated network catch-up.
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    document.dispatchEvent(new Event('visibilitychange'));
    expect(onConnected).toHaveBeenCalledTimes(0);

    window.dispatchEvent(new Event('online'));
    expect(onConnected).toHaveBeenCalledTimes(1);
  });

  it('still refreshes after real gaps: long background, offline->online, dropped stream, and a new away period', () => {
    const onConnected = vi.fn();
    const Subscriber = () => {
      const api = useApi();
      useEffect(() => api.connectWorkbenchEvents({ onConnected }), [api]);
      return null;
    };

    render(<ApiProvider><Subscriber /></ApiProvider>);
    emitHandshake(1);
    emitControllerLeg(true);
    emitHeartbeat();
    onConnected.mockClear();

    // 1) Long background beyond stale window recycles the stream and refreshes.
    setVisibility('hidden');
    vi.advanceTimersByTime(STALE_AFTER_MS);
    setVisibility('visible');
    expect(FakeEventSource.instances).toHaveLength(2);
    expect(FakeEventSource.instances[0].closed).toBe(true);
    expect(onConnected).toHaveBeenCalledTimes(1);
    emitHandshake(2);
    emitControllerLeg(true);
    emitHeartbeat();
    expect(onConnected).toHaveBeenCalledTimes(2);

    // 2) Real offline -> online transition even immediately after a wake refreshes.
    window.dispatchEvent(new Event('offline'));
    vi.advanceTimersByTime(50);
    window.dispatchEvent(new Event('online'));
    expect(onConnected).toHaveBeenCalledTimes(3);

    // 3) New away period starting after the previous wake refreshes (not coalesced).
    vi.advanceTimersByTime(50);
    setVisibility('hidden');
    vi.advanceTimersByTime(50);
    setVisibility('visible');
    expect(onConnected).toHaveBeenCalledTimes(4);

    // 4) Dropped stream reconnects and refreshes on handshake.
    FakeEventSource.latest().onerror?.(new Event('error'));
    vi.advanceTimersByTime(WORKBENCH_EVENT_RETRY_INITIAL_MS);
    expect(FakeEventSource.instances).toHaveLength(3);
    emitHandshake(3);
    emitControllerLeg(true);
    expect(onConnected).toHaveBeenCalledTimes(5);
  });

  it('evicts pre-gap and pre-invalidation in-flight GETs so catch-up reads never join stale responses', async () => {
    const inboxResolvers: Array<(payload: unknown) => void> = [];
    const vaultResolvers: Array<(payload: unknown) => void> = [];
    const fetchMock = vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.startsWith('/api/inbox')) {
        return new Promise<Response>((resolve) => {
          inboxResolvers.push((payload) => resolve(Response.json(payload)));
        });
      }
      if (url.startsWith('/api/vault/requests')) {
        return new Promise<Response>((resolve) => {
          vaultResolvers.push((payload) => resolve(Response.json(payload)));
        });
      }
      return Promise.resolve(Response.json({ ok: true }));
    });
    vi.stubGlobal('fetch', fetchMock);

    let apiHandle!: ReturnType<typeof useApi>;
    const Harness = () => {
      const api = useApi();
      apiHandle = api;
      useEffect(() => api.connectWorkbenchEvents({}), [api]);
      return null;
    };

    render(<ApiProvider><Harness /></ApiProvider>);
    emitHandshake(1);
    emitControllerLeg(true);

    // Pre-gap GET starts before hiding and stays pending across the away period.
    const preGap = apiHandle.listInbox({ platform: 'avibe', limit: 30, cache: false, handleError: false });
    expect(inboxResolvers).toHaveLength(1);

    vi.advanceTimersByTime(100);
    setVisibility('hidden');
    vi.advanceTimersByTime(500);
    setVisibility('visible');

    // Post-gap GET must NOT join the pre-gap in-flight GET.
    const postGap = apiHandle.listInbox({ platform: 'avibe', limit: 30, cache: false, handleError: false });
    expect(inboxResolvers).toHaveLength(2);
    inboxResolvers[0]({ sessions: [{ session_id: 'old' }], unread_by_session: {} });
    inboxResolvers[1]({ sessions: [{ session_id: 'fresh' }], unread_by_session: {} });
    expect(await preGap).toMatchObject({ sessions: [{ session_id: 'old' }] });
    expect(await postGap).toMatchObject({ sessions: [{ session_id: 'fresh' }] });

    // Pre-event GET starts, SSE vaults.updated arrives -> post-event GET fetches fresh.
    const preEvent = apiHandle.getVaultRequests({ status: 'pending' }, { cache: false, handleError: false });
    expect(vaultResolvers).toHaveLength(1);
    FakeEventSource.latest().emit('vaults.updated', {
      type: 'vaults.updated',
      data: { scope: 'requests' },
    });
    const postEvent = apiHandle.getVaultRequests({ status: 'pending' }, { cache: false, handleError: false });
    expect(vaultResolvers).toHaveLength(2);
    vaultResolvers[0]({ requests: [{ id: 'old' }] });
    vaultResolvers[1]({ requests: [{ id: 'new' }] });
    expect(await preEvent).toEqual({ requests: [{ id: 'old' }] });
    expect(await postEvent).toEqual({ requests: [{ id: 'new' }] });
  });

  it('evicts background reads started while hidden before issuing wake catch-up requests', async () => {
    const vaultResolvers: Array<(payload: unknown) => void> = [];
    const fetchMock = vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.startsWith('/api/vault/requests')) {
        return new Promise<Response>((resolve) => {
          vaultResolvers.push((payload) => resolve(Response.json(payload)));
        });
      }
      return Promise.resolve(Response.json({ ok: true }));
    });
    vi.stubGlobal('fetch', fetchMock);

    let apiHandle!: ReturnType<typeof useApi>;
    let returnRead!: Promise<unknown>;
    const Harness = () => {
      const api = useApi();
      apiHandle = api;
      useEffect(() => api.connectWorkbenchEvents({
        onConnected: () => {
          returnRead = api.getVaultRequests({ status: 'pending' }, { cache: false, handleError: false });
        },
      }), [api]);
      return null;
    };

    render(<ApiProvider><Harness /></ApiProvider>);
    emitHandshake(1);
    emitControllerLeg(true);
    vaultResolvers.splice(0).forEach((resolve) => resolve({ requests: [] }));

    // Page goes hidden; while hidden, a background event triggers a GET that stays pending.
    setVisibility('hidden');
    vi.advanceTimersByTime(100);
    const backgroundRead = apiHandle.getVaultRequests({ status: 'pending' }, { cache: false, handleError: false });
    expect(vaultResolvers).toHaveLength(1);

    // Return triggers onConnected catch-up: it must NOT join the background read from the away gap.
    vi.advanceTimersByTime(500);
    setVisibility('visible');
    expect(vaultResolvers).toHaveLength(2);

    vaultResolvers[0]({ requests: [{ id: 'stale-during-gap' }] });
    vaultResolvers[1]({ requests: [{ id: 'fresh-on-return' }] });
    expect(await backgroundRead).toEqual({ requests: [{ id: 'stale-during-gap' }] });
    expect(await returnRead).toEqual({ requests: [{ id: 'fresh-on-return' }] });
  });

  it('evicts in-flight GETs on stream handshake and controller-leg recovery while deduplicating onConnected callers', async () => {
    const inboxResolvers: Array<(payload: unknown) => void> = [];
    const fetchMock = vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.startsWith('/api/inbox')) {
        return new Promise<Response>((resolve) => {
          inboxResolvers.push((payload) => resolve(Response.json(payload)));
        });
      }
      return Promise.resolve(Response.json({ ok: true }));
    });
    vi.stubGlobal('fetch', fetchMock);

    let apiHandle!: ReturnType<typeof useApi>;
    const SubscriberA = () => {
      const api = useApi();
      apiHandle = api;
      useEffect(() => api.connectWorkbenchEvents({
        onConnected: () => {
          void api.listInbox({ platform: 'avibe', limit: 30, cache: false, handleError: false });
        },
      }), [api]);
      return null;
    };
    const SubscriberB = () => {
      const api = useApi();
      useEffect(() => api.connectWorkbenchEvents({
        onConnected: () => {
          void api.listInbox({ platform: 'avibe', limit: 30, cache: false, handleError: false });
        },
      }), [api]);
      return null;
    };

    render(<ApiProvider><SubscriberA /><SubscriberB /></ApiProvider>);
    // Before handshake completes, a pre-subscription GET starts.
    const preHandshake = apiHandle.listInbox({ platform: 'avibe', limit: 30, cache: false, handleError: false });
    expect(inboxResolvers).toHaveLength(1);

    // Handshake evicts the pre-subscription GET, then SubscriberA + SubscriberB share 1 fresh GET.
    emitHandshake(1);
    emitControllerLeg(true);
    expect(inboxResolvers).toHaveLength(2);
    inboxResolvers.splice(0).forEach((resolve) => resolve({ sessions: [], unread_by_session: {} }));
    await preHandshake;

    // Controller leg drops; a GET starts while disconnected, then leg recovers.
    emitControllerLeg(false);
    const duringOutage = apiHandle.listInbox({ platform: 'avibe', limit: 30, cache: false, handleError: false });
    expect(inboxResolvers).toHaveLength(1);

    emitControllerLeg(true);
    expect(inboxResolvers).toHaveLength(2);
    inboxResolvers.splice(0).forEach((resolve) => resolve({ sessions: [], unread_by_session: {} }));
    await duringOutage;
  });

  it('does not swallow online arriving 50 ms after a gap wake (lid-open without offline event)', () => {
    const onConnected = vi.fn();
    const Subscriber = () => {
      const api = useApi();
      useEffect(() => api.connectWorkbenchEvents({ onConnected }), [api]);
      return null;
    };

    render(<ApiProvider><Subscriber /></ApiProvider>);
    emitHandshake(1);
    emitControllerLeg(true);
    emitHeartbeat();
    onConnected.mockClear();

    // Lid opens: visibilitychange fires while Wi-Fi is not yet associated (no offline event).
    setVisibility('hidden');
    vi.advanceTimersByTime(5_000);
    setVisibility('visible');
    expect(onConnected).toHaveBeenCalledTimes(1);

    // 50 ms later (well within 250 ms), Wi-Fi finishes associating and fires online.
    vi.advanceTimersByTime(50);
    window.dispatchEvent(new Event('online'));
    expect(onConnected).toHaveBeenCalledTimes(2);
  });

  it('handles a reactivation-time POST interleaved with wake GETs without returning pre-POST data', async () => {
    document.cookie = 'vibe_csrf_token=test-csrf';
    const resolvers: Array<{ url: string; method: string; resolve: (payload: unknown) => void }> = [];
    const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method || 'GET').toUpperCase();
      if (url === '/api/asr/status') return Promise.resolve(Response.json({ ok: true }));
      return new Promise<Response>((resolve) => {
        resolvers.push({ url, method, resolve: (payload) => resolve(Response.json(payload)) });
      });
    });
    vi.stubGlobal('fetch', fetchMock);

    let postReturnRead!: Promise<unknown>;
    const InterleavedSurface = () => {
      const api = useApi();
      useEffect(() => {
        const stopReactivation = onPageReactivated(() => {
          void api.listInbox({ platform: 'avibe', limit: 30, cache: false, handleError: false });
          void api.markSessionRead('ses_1', undefined, { handleError: false });
        });
        const stopEvents = api.connectWorkbenchEvents({
          onConnected: () => {
            postReturnRead = api.listInbox({ platform: 'avibe', limit: 30, cache: false, handleError: false });
            void api.getTurnState('ses_1', { handleError: false });
          },
        });
        return () => {
          stopReactivation();
          stopEvents();
        };
      }, [api]);
      return null;
    };

    render(<ApiProvider><InterleavedSurface /></ApiProvider>);
    emitHandshake(1);
    emitControllerLeg(true);
    resolvers.splice(0).forEach((entry) => entry.resolve({ ok: true, sessions: [], unread_by_session: {} }));

    setVisibility('hidden');
    await vi.advanceTimersByTimeAsync(400);
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    document.dispatchEvent(new Event('visibilitychange'));
    window.dispatchEvent(new Event('focus'));
    window.dispatchEvent(new Event('online'));
    window.dispatchEvent(new Event('pageshow'));
    await vi.advanceTimersByTimeAsync(0);

    // Coarse invalidation on markSessionRead POST separates the pre-POST and post-POST inbox GETs
    // (2 inbox GETs + 1 turn-state GET + 1 mark-read POST = 4 requests total, still 1 wake wave).
    const inboxGets = resolvers.filter((entry) => entry.method === 'GET' && entry.url.startsWith('/api/inbox'));
    const turnGets = resolvers.filter((entry) => entry.method === 'GET' && entry.url.endsWith('/turn-state'));
    const posts = resolvers.filter((entry) => entry.method === 'POST');
    expect(inboxGets).toHaveLength(2);
    expect(turnGets).toHaveLength(1);
    expect(posts).toHaveLength(1);

    inboxGets[0].resolve({ sessions: [], unread_by_session: { ses_1: 1 } });
    posts[0].resolve({ ok: true, updated: 1, unread_by_session: {} });
    inboxGets[1].resolve({ sessions: [], unread_by_session: {} });
    turnGets[0].resolve({ in_flight: false });
    expect(await postReturnRead).toEqual({ sessions: [], unread_by_session: {} });
  });
});

describe('ApiProvider kept-stream wake liveness proof', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    document.hasFocus = () => true;
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    FakeEventSource.instances = [];
    vi.stubGlobal('EventSource', FakeEventSource);
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => Response.json({ ok: true, sessions: [], unread_by_session: {}, requests: [] })),
    );
  });

  afterEach(() => {
    cleanup();
    Reflect.deleteProperty(document, 'hasFocus');
    vi.unstubAllGlobals();
    vi.useRealTimers();
    vi.clearAllMocks();
  });

  const Subscriber = ({ onConnected }: { onConnected?: () => void }) => {
    const api = useApi();
    useEffect(() => api.connectWorkbenchEvents({ onConnected }), [api, onConnected]);
    return null;
  };

  it('retries ping once at 3s and recycles a silent kept WS stream at 5s (not before)', () => {
    const onConnected = vi.fn();
    render(<ApiProvider><Subscriber onConnected={onConnected} /></ApiProvider>);
    emitHandshake(1, { ping: true });
    emitControllerLeg(true);
    emitHeartbeat();
    onConnected.mockClear();

    const first = FakeEventSource.latest();
    setVisibility('hidden');
    vi.advanceTimersByTime(5_000);
    setVisibility('visible');

    // Kept on wake, probed once, and NOT retried or recycled before 3s.
    expect(FakeEventSource.instances).toHaveLength(1);
    expect(first.closed).toBe(false);
    expect(first.pings).toBe(1);
    expect(onConnected).toHaveBeenCalledTimes(1);

    vi.advanceTimersByTime(WORKBENCH_EVENT_WAKE_PROOF_MS - 1);
    expect(first.pings).toBe(1);
    expect(FakeEventSource.instances).toHaveLength(1);
    expect(first.closed).toBe(false);

    // At 3s with no reply, sends ONE retry ping and stays open until 5s.
    vi.advanceTimersByTime(1);
    expect(first.pings).toBe(2);
    expect(FakeEventSource.instances).toHaveLength(1);
    expect(first.closed).toBe(false);

    vi.advanceTimersByTime(WORKBENCH_EVENT_WAKE_PROOF_RETRY_MS - 1);
    expect(first.pings).toBe(2);
    expect(FakeEventSource.instances).toHaveLength(1);
    expect(first.closed).toBe(false);

    // At 5s total with still no heartbeat reply, defers one macrotask and then recycles immediately.
    vi.advanceTimersByTime(1);
    expect(first.closed).toBe(false);
    vi.advanceTimersToNextTimer();
    expect(first.closed).toBe(true);
    expect(FakeEventSource.instances).toHaveLength(2);
    expect(FakeEventSource.latest().closed).toBe(false);
    expect(first.pings).toBe(2);

    // Late heartbeat on the closed recycled stream must be ignored.
    first.emit('heartbeat', { interval_ms: WORKBENCH_EVENT_HEARTBEAT_FALLBACK_MS });
    expect(FakeEventSource.instances).toHaveLength(2);
    expect(FakeEventSource.latest().closed).toBe(false);
  });

  it('keeps a healthy WS stream when a heartbeat arrives on the initial or 3s retry ping', () => {
    render(<ApiProvider><Subscriber /></ApiProvider>);
    emitHandshake(1, { ping: true });
    emitControllerLeg(true);
    emitHeartbeat();

    const first = FakeEventSource.latest();
    setVisibility('hidden');
    vi.advanceTimersByTime(5_000);
    setVisibility('visible');
    expect(first.pings).toBe(1);

    // Initial ping answered at 1.5s -> kept without retrying.
    vi.advanceTimersByTime(1_500);
    emitHeartbeat();
    vi.advanceTimersByTime(WORKBENCH_EVENT_WAKE_PROOF_TOTAL_MS + 2_000);
    expect(first.pings).toBe(1);
    expect(FakeEventSource.instances).toHaveLength(1);
    expect(first.closed).toBe(false);

    // Next wake: first ping dropped / slow radio wake; 3s retry ping answered at 3.5s -> kept.
    setVisibility('hidden');
    vi.advanceTimersByTime(5_000);
    setVisibility('visible');
    expect(first.pings).toBe(2);

    vi.advanceTimersByTime(WORKBENCH_EVENT_WAKE_PROOF_MS);
    expect(first.pings).toBe(3);
    vi.advanceTimersByTime(500);
    emitHeartbeat();
    vi.advanceTimersByTime(WORKBENCH_EVENT_WAKE_PROOF_TOTAL_MS);
    expect(FakeEventSource.instances).toHaveLength(1);
    expect(first.closed).toBe(false);
  });

  it('requires a post-ping heartbeat (not a buffered event or stale pre-wake beat) to satisfy ping proof, while fallback accepts any frame', () => {
    render(<ApiProvider><Subscriber /></ApiProvider>);
    emitHandshake(1, { ping: true });
    emitControllerLeg(true);
    emitHeartbeat();

    // Stale heartbeat right before wake (0ms gap before hiding) must NOT satisfy ping proof,
    // and a buffered non-heartbeat `message.new` frame must NOT satisfy ping proof either.
    const first = FakeEventSource.latest();
    setVisibility('hidden');
    vi.advanceTimersByTime(5_000);
    setVisibility('visible');
    expect(first.pings).toBe(1);

    vi.advanceTimersByTime(1_000);
    first.emit('message.new', {
      type: 'message.new',
      data: { id: 'm1', session_id: 'ses_1', role: 'assistant', text: 'buffered' },
    });

    // Still retries at 3s and recycles at 5s because no post-ping heartbeat arrived.
    vi.advanceTimersByTime(WORKBENCH_EVENT_WAKE_PROOF_MS - 1_000);
    expect(first.pings).toBe(2);
    vi.advanceTimersByTime(WORKBENCH_EVENT_WAKE_PROOF_RETRY_MS);
    vi.advanceTimersToNextTimer();
    expect(first.closed).toBe(true);
    expect(FakeEventSource.instances).toHaveLength(2);

    // On an older server (no ping support -> fallback mode), a live event frame DOES keep it.
    const second = FakeEventSource.latest();
    emitHandshake(2);
    emitControllerLeg(true);
    emitHeartbeat();
    setVisibility('hidden');
    vi.advanceTimersByTime(5_000);
    setVisibility('visible');
    expect(second.pings).toBe(0);

    vi.advanceTimersByTime(1_000);
    second.emit('message.new', {
      type: 'message.new',
      data: { id: 'm2', session_id: 'ses_1', role: 'assistant', text: 'live-fallback' },
    });
    vi.advanceTimersByTime(WORKBENCH_EVENT_HEARTBEAT_FALLBACK_MS + WORKBENCH_EVENT_WAKE_PROOF_MS);
    expect(FakeEventSource.instances).toHaveLength(2);
    expect(second.closed).toBe(false);
  });

  it('sends at most one ping per wake burst and does not extend the 3s/5s deadlines', () => {
    render(<ApiProvider><Subscriber /></ApiProvider>);
    emitHandshake(1, { ping: true });
    emitControllerLeg(true);
    emitHeartbeat();

    const first = FakeEventSource.latest();
    setVisibility('hidden');
    vi.advanceTimersByTime(5_000);

    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    document.dispatchEvent(new Event('visibilitychange'));
    window.dispatchEvent(new Event('focus'));
    window.dispatchEvent(new Event('pageshow'));
    window.dispatchEvent(new Event('online'));
    expect(first.pings).toBe(1);

    // A later online signal while the proof is still pending must not re-ping or extend.
    vi.advanceTimersByTime(500);
    window.dispatchEvent(new Event('online'));
    expect(first.pings).toBe(1);

    vi.advanceTimersByTime(WORKBENCH_EVENT_WAKE_PROOF_MS - 500);
    expect(first.pings).toBe(2);
    vi.advanceTimersByTime(WORKBENCH_EVENT_WAKE_PROOF_RETRY_MS - 1);
    expect(FakeEventSource.instances).toHaveLength(1);
    vi.advanceTimersByTime(1);
    vi.advanceTimersToNextTimer();
    expect(first.closed).toBe(true);
    expect(FakeEventSource.instances).toHaveLength(2);
  });

  it('defers recycle by one macrotask so a queued reply wins, and clears pending proof on hide so the next wake pings afresh', () => {
    render(<ApiProvider><Subscriber /></ApiProvider>);
    emitHandshake(1, { ping: true });
    emitControllerLeg(true);
    emitHeartbeat();

    const first = FakeEventSource.latest();
    setVisibility('hidden');
    vi.advanceTimersByTime(5_000);
    setVisibility('visible');
    expect(first.pings).toBe(1);

    // Hide while proof is pending: timer is cleared, no hidden recycle, and the
    // subsequent wake sends a fresh ping instead of returning early.
    vi.advanceTimersByTime(1_000);
    setVisibility('hidden');
    vi.advanceTimersByTime(10_000);
    expect(first.closed).toBe(false);
    expect(FakeEventSource.instances).toHaveLength(1);

    setVisibility('visible');
    expect(first.pings).toBe(2);

    // Advance to the 3s retry ping, then hit the 5s deadline: the outer timer
    // defers recycling by one macrotask (0ms) so an already-queued heartbeat
    // running before that macrotask saves the healthy stream.
    vi.advanceTimersByTime(WORKBENCH_EVENT_WAKE_PROOF_MS);
    expect(first.pings).toBe(3);
    vi.advanceTimersByTime(WORKBENCH_EVENT_WAKE_PROOF_RETRY_MS);
    expect(first.closed).toBe(false);
    emitHeartbeat();
    vi.advanceTimersByTime(10);
    expect(FakeEventSource.instances).toHaveLength(1);
    expect(first.closed).toBe(false);
  });

  it('handles kept-stream branches after a heartbeat lands inside the hide interval (skip <3s, ping >=3s, SSE/old server no-proof)', () => {
    render(<ApiProvider><Subscriber /></ApiProvider>);
    emitHandshake(1, { ping: true });
    emitControllerLeg(true);
    emitHeartbeat();

    const first = FakeEventSource.latest();
    // 1) Heartbeat after hide edge, <3s old at wake -> skip ping (socket just proved itself).
    setVisibility('hidden');
    vi.advanceTimersByTime(4_000);
    emitHeartbeat();
    vi.advanceTimersByTime(1_000);
    setVisibility('visible');
    expect(first.pings).toBe(0);
    vi.advanceTimersByTime(WORKBENCH_EVENT_WAKE_PROOF_TOTAL_MS + 1_000);
    expect(FakeEventSource.instances).toHaveLength(1);
    expect(first.closed).toBe(false);

    // 2) Heartbeat after hide edge, >=3s old at wake -> still pings and recycles at 5s if dead.
    setVisibility('hidden');
    vi.advanceTimersByTime(2_000);
    emitHeartbeat();
    vi.advanceTimersByTime(WORKBENCH_EVENT_WAKE_PROOF_MS);
    setVisibility('visible');
    expect(first.pings).toBe(1);
    vi.advanceTimersByTime(WORKBENCH_EVENT_WAKE_PROOF_MS);
    expect(first.pings).toBe(2);
    vi.advanceTimersByTime(WORKBENCH_EVENT_WAKE_PROOF_RETRY_MS);
    vi.advanceTimersToNextTimer();
    expect(first.closed).toBe(true);
    expect(FakeEventSource.instances).toHaveLength(2);

    // 3) SSE / non-ping transport surviving the gap (heartbeat after hide edge) -> no proof armed.
    const second = FakeEventSource.latest();
    second.pingEnabled = false;
    emitHandshake(2, { ping: true });
    emitControllerLeg(true);
    emitHeartbeat();
    setVisibility('hidden');
    vi.advanceTimersByTime(2_000);
    emitHeartbeat();
    vi.advanceTimersByTime(5_000);
    setVisibility('visible');
    expect(second.pings).toBe(0);
    // Remains open well past 5s (and past 18s fallback) since it proved itself across the gap.
    vi.advanceTimersByTime(WORKBENCH_EVENT_HEARTBEAT_FALLBACK_MS + WORKBENCH_EVENT_WAKE_PROOF_MS + 5_000);
    expect(FakeEventSource.instances).toHaveLength(2);
    expect(second.closed).toBe(false);
  });

  it('never sends ping on an older server or SSE and falls back to one missed heartbeat + 3s grace', () => {
    render(<ApiProvider><Subscriber /></ApiProvider>);
    // Older server: no `ping: true` in connected frame.
    emitHandshake(1);
    emitControllerLeg(true);
    emitHeartbeat();

    const first = FakeEventSource.latest();
    setVisibility('hidden');
    vi.advanceTimersByTime(5_000);
    setVisibility('visible');

    // Never sends ping (avoids 1008 on old servers), waits 15s - 5s + 3s = 13s.
    expect(first.pings).toBe(0);
    const expectedFallbackMs = WORKBENCH_EVENT_HEARTBEAT_FALLBACK_MS - 5_000 + WORKBENCH_EVENT_WAKE_PROOF_MS;
    vi.advanceTimersByTime(expectedFallbackMs - 1);
    expect(FakeEventSource.instances).toHaveLength(1);
    expect(first.closed).toBe(false);

    vi.advanceTimersByTime(1);
    vi.advanceTimersToNextTimer();
    expect(first.closed).toBe(true);
    expect(FakeEventSource.instances).toHaveLength(2);
  });

  it('clears the wake proof on stream replacement and unmount, and ignores late replies on closed streams', () => {
    const { unmount } = render(<ApiProvider><Subscriber /></ApiProvider>);
    emitHandshake(1, { ping: true });
    emitControllerLeg(true);
    emitHeartbeat();

    const first = FakeEventSource.latest();
    setVisibility('hidden');
    vi.advanceTimersByTime(5_000);
    setVisibility('visible');
    expect(first.pings).toBe(1);

    // Stream drops and is replaced before the 3s retry / 5s recycle elapses.
    vi.advanceTimersByTime(1_000);
    first.onerror?.(new Event('error'));
    vi.advanceTimersByTime(WORKBENCH_EVENT_RETRY_INITIAL_MS);
    expect(FakeEventSource.instances).toHaveLength(2);
    const second = FakeEventSource.latest();
    emitHandshake(2, { ping: true });
    emitControllerLeg(true);

    // Late heartbeat on the closed first stream must be ignored, and the first
    // stream's old proof timer must NOT double-recycle the replacement stream.
    first.emit('heartbeat', { interval_ms: WORKBENCH_EVENT_HEARTBEAT_FALLBACK_MS });
    vi.advanceTimersByTime(WORKBENCH_EVENT_WAKE_PROOF_TOTAL_MS + 2_000);
    expect(FakeEventSource.instances).toHaveLength(2);
    expect(second.closed).toBe(false);

    // Arm a wake proof on the second stream, then unmount (StrictMode cleanup)
    // before 3s: no replacement stream may open after unmount.
    setVisibility('hidden');
    vi.advanceTimersByTime(5_000);
    setVisibility('visible');
    expect(second.pings).toBe(1);

    unmount();
    vi.advanceTimersByTime(WORKBENCH_EVENT_WAKE_PROOF_TOTAL_MS + 5_000);
    expect(FakeEventSource.instances).toHaveLength(2);
    expect(second.closed).toBe(true);
  });

  it('defers a back-to-back online ping past the server rate-limit cooldown so healthy streams are not falsely recycled', () => {
    render(<ApiProvider><Subscriber /></ApiProvider>);
    emitHandshake(1, { ping: true });
    emitControllerLeg(true);
    emitHeartbeat();

    const first = FakeEventSource.latest();
    setVisibility('hidden');
    vi.advanceTimersByTime(5_000);
    setVisibility('visible');
    expect(first.pings).toBe(1);

    // Ping #1 is answered quickly (20 ms), clearing the first proof timer.
    vi.advanceTimersByTime(20);
    emitHeartbeat();

    // 30 ms later (50 ms after wake), a delayed `online` event arrives (undated
    // network wake -> survivedTheGap is false). Must NOT immediately re-ping
    // inside the server's 1s rate-limit window.
    vi.advanceTimersByTime(30);
    window.dispatchEvent(new Event('online'));
    expect(first.pings).toBe(1);

    // Still waiting out the cooldown just before WORKBENCH_EVENT_PING_COOLDOWN_MS.
    vi.advanceTimersByTime(WORKBENCH_EVENT_PING_COOLDOWN_MS - 31);
    expect(first.pings).toBe(1);
    expect(first.closed).toBe(false);

    // Once cooldown elapses, the deferred ping fires outside the server's 1s
    // rate-limit window; when the server answers it, the healthy stream stays open.
    vi.advanceTimersByTime(1);
    expect(first.pings).toBe(2);
    vi.advanceTimersByTime(20);
    emitHeartbeat();
    vi.advanceTimersByTime(WORKBENCH_EVENT_WAKE_PROOF_TOTAL_MS + 5_000);
    expect(FakeEventSource.instances).toHaveLength(1);
    expect(first.closed).toBe(false);

    // And if a second `online` arrives right after a reply on a socket that
    // actually died during the network change, the deferred ping retries at 3s
    // and recycles at 5s (total cooldown + 5s instead of 45s).
    vi.advanceTimersByTime(50);
    window.dispatchEvent(new Event('online'));
    expect(first.pings).toBe(3);
    vi.advanceTimersByTime(20);
    emitHeartbeat();
    vi.advanceTimersByTime(30);
    window.dispatchEvent(new Event('online'));
    expect(first.pings).toBe(3);

    vi.advanceTimersByTime(WORKBENCH_EVENT_PING_COOLDOWN_MS - 30);
    expect(first.pings).toBe(4);
    vi.advanceTimersByTime(WORKBENCH_EVENT_WAKE_PROOF_MS);
    expect(first.pings).toBe(5);
    vi.advanceTimersByTime(WORKBENCH_EVENT_WAKE_PROOF_RETRY_MS - 1);
    expect(FakeEventSource.instances).toHaveLength(1);
    vi.advanceTimersByTime(1);
    vi.advanceTimersToNextTimer();
    expect(first.closed).toBe(true);
    expect(FakeEventSource.instances).toHaveLength(2);
  });
});
