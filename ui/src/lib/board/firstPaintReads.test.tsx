// @vitest-environment jsdom
// The page with the board on mounts `useBoard` and `useAsks` while the event stream is still
// connecting; the stream's `connected` edge then arrives about 200 ms later (walk 3, problem 6).
import { act, cleanup, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { WorkbenchEventHandlers } from '@/context/ApiContext';

import { useAsks } from './useAsks';
import { useBoard } from './useBoard';

const mockApiFetch = vi.hoisted(() => vi.fn());
const handlerSets = new Set<WorkbenchEventHandlers>();
let streamState: 'reconnecting' | 'connected' = 'reconnecting';

// Mirrors `connectWorkbenchEvents`: the current state is delivered on subscription (a microtask),
// and every state change and `connected` edge goes to every subscriber.
const mockConnectWorkbenchEvents = vi.hoisted(() =>
  vi.fn((handlers: WorkbenchEventHandlers) => {
    handlerSets.add(handlers);
    queueMicrotask(() => {
      if (handlerSets.has(handlers)) handlers.onConnectionState?.(streamState);
    });
    return () => {
      handlerSets.delete(handlers);
    };
  }),
);

vi.mock('@/lib/apiFetch', () => ({
  apiFetch: (...args: unknown[]) => mockApiFetch(...args),
}));

vi.mock('@/context/ApiContext', () => ({
  useApi: () => ({
    connectWorkbenchEvents: mockConnectWorkbenchEvents,
    sendSessionMessage: vi.fn(),
  }),
}));

function streamConnects() {
  streamState = 'connected';
  for (const handlers of [...handlerSets]) handlers.onConnectionState?.('connected');
  for (const handlers of [...handlerSets]) handlers.onConnected?.();
}

function streamDrops() {
  streamState = 'reconnecting';
  for (const handlers of [...handlerSets]) handlers.onConnectionState?.('reconnecting');
}

function delayedJson(body: unknown, ms: number, status = 200): Promise<Response> {
  return new Promise((resolve) => {
    setTimeout(
      () =>
        resolve(
          new Response(JSON.stringify(body), {
            status,
            headers: { 'Content-Type': 'application/json' },
          }),
        ),
      ms,
    );
  });
}

function readsOf(path: string): number {
  return mockApiFetch.mock.calls.filter(([url]) => url === path).length;
}

function mountPage() {
  return renderHook(() => {
    useBoard({ enabled: true });
    useAsks({ enabled: true });
  });
}

async function advance(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

describe('first paint of the page with the board on', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    handlerSets.clear();
    streamState = 'reconnecting';
    mockApiFetch.mockReset();
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
  });

  it('reads /api/board and /api/inbox/envelopes once each when the stream connects right after mount, and again on a later reconnect', async () => {
    // The board read finishes before the stream connects; the envelopes read is still in flight.
    mockApiFetch.mockImplementation((url: string) =>
      url === '/api/board'
        ? delayedJson({ enabled: true, bots: [], sessions: [] }, 100)
        : delayedJson({ enabled: true, rows: [], truncated: false }, 300),
    );

    mountPage();
    await advance(200);
    act(() => streamConnects());
    await advance(1_800);

    expect(readsOf('/api/board')).toBe(1);
    expect(readsOf('/api/inbox/envelopes')).toBe(1);

    // A reconnect after a gap is a catch-up even inside the 5 s window.
    act(() => streamDrops());
    await advance(500);
    act(() => streamConnects());
    await advance(400);

    expect(readsOf('/api/board')).toBe(2);
    expect(readsOf('/api/inbox/envelopes')).toBe(2);
  });

  it('reads again once when the mount read in flight at the connected edge fails', async () => {
    mockApiFetch
      .mockImplementationOnce(() => delayedJson({ error: 'unavailable' }, 300, 503))
      .mockImplementation(() => delayedJson({ enabled: true, bots: [], sessions: [] }, 50));

    renderHook(() => useBoard({ enabled: true }));
    await advance(200);
    act(() => streamConnects());
    await advance(1_800);

    expect(readsOf('/api/board')).toBe(2);
  });

  it('treats the first connected edge as a reconnect when the stream was already up at mount', async () => {
    streamState = 'connected';
    mockApiFetch.mockImplementation(() =>
      delayedJson({ enabled: true, bots: [], sessions: [] }, 50),
    );

    renderHook(() => useBoard({ enabled: true }));
    await advance(1_000);
    expect(readsOf('/api/board')).toBe(1);

    act(() => streamDrops());
    await advance(500);
    act(() => streamConnects());
    await advance(100);

    expect(readsOf('/api/board')).toBe(2);
  });
});
