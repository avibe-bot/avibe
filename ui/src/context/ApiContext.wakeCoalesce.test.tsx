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
  WORKBENCH_EVENT_RETRY_INITIAL_MS,
  workbenchEventStaleAfterMs,
} from '../lib/workbenchEventConnection';
import { ApiProvider, useApi } from './ApiContext';

const STALE_AFTER_MS = workbenchEventStaleAfterMs(WORKBENCH_EVENT_HEARTBEAT_FALLBACK_MS);

class FakeEventSource {
  static readonly OPEN = 1;
  static instances: FakeEventSource[] = [];

  readyState = FakeEventSource.OPEN;
  closed = false;
  onerror: ((event: Event) => void) | null = null;
  private readonly listeners = new Map<string, Set<(event: MessageEvent) => void>>();

  constructor(readonly url: string) {
    FakeEventSource.instances.push(this);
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

const emitHandshake = (subId: number) => {
  FakeEventSource.latest().emit('connected', {
    sub_id: subId,
    interval_ms: WORKBENCH_EVENT_HEARTBEAT_FALLBACK_MS,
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
});
