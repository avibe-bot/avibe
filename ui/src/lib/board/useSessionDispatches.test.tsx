// @vitest-environment jsdom
import type { ReactNode } from 'react';
import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { WorkbenchEventHandlers } from '@/context/ApiContext';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import { RouteSurfaceActiveContext } from '@/lib/routeSurfaceActivity';
import { OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';

import {
  BoardFeedApiError,
  sessionDispatchesApi,
  sessionDispatchesPath,
} from './boardFeed';
import { BOARD_READ_BYPASS_MS, BOARD_READ_THROTTLE_MS } from './readThrottle';
import { useSessionDispatches } from './useSessionDispatches';

const mockApiFetch = vi.hoisted(() => vi.fn());
let eventHandlers: WorkbenchEventHandlers | null = null;
const mockDisconnect = vi.hoisted(() => vi.fn());
const mockConnectWorkbenchEvents = vi.hoisted(() =>
  vi.fn((handlers: WorkbenchEventHandlers) => {
    eventHandlers = handlers;
    return () => {
      mockDisconnect();
      if (eventHandlers === handlers) eventHandlers = null;
    };
  }),
);

vi.mock('@/lib/apiFetch', () => ({
  apiFetch: (...args: unknown[]) => mockApiFetch(...args),
}));

vi.mock('@/context/ApiContext', () => ({
  useApi: () => ({
    connectWorkbenchEvents: mockConnectWorkbenchEvents,
  }),
}));

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function makeWrapper(
  sessionWhiteboard = true,
  routeActive = true,
  readerPrincipal = 'owner',
) {
  return function Wrapper({ children }: { children: ReactNode }) {
    return (
      <RouteSurfaceActiveContext.Provider value={routeActive}>
        <InstanceAuthorizationContext.Provider
          value={{
            remote: false,
            instanceKind: null,
            instanceRole: 'owner',
            capabilities: OWNER_INSTANCE_CAPABILITIES,
            sessionWhiteboard,
            readerPrincipal,
          }}
        >
          {children}
        </InstanceAuthorizationContext.Provider>
      </RouteSurfaceActiveContext.Provider>
    );
  };
}

let uniqueSeq = 0;
const nextPrincipal = () => `owner-dispatches-${++uniqueSeq}`;

describe('sessionDispatchesApi', () => {
  beforeEach(() => {
    mockApiFetch.mockReset();
  });

  it('normalizes rows, under/under_counts, line, finished_more and drops malformed entries', async () => {
    mockApiFetch.mockResolvedValueOnce(
      jsonResponse({
        line: 'Coordinating release train',
        finished_more: 3,
        truncated: true,
        rows: [
          {
            session_id: 'ses_child_1',
            title: 'PR C12 Summary Heads',
            state: 'go',
            state_at: '2026-12-21T01:00:00Z',
            line: 'Writing tests',
            line_at: '2026-12-21T00:58:00Z',
            asks_open: 1,
            blocked: false,
            under: ['s', 'g', 'invalid', 'd'],
            under_total: 10,
            under_counts: { s: 1, g: 2, w: 0, d: 7 },
          },
          {
            session_id: 'ses_child_2',
            title: '',
            state: 'done',
            state_at: '2026-12-21T00:30:00Z',
            under: ['g', 'd', 'd'],
          },
          { session_id: '', state: 'go' },
          { session_id: 'bad_state', state: 'unknown' },
        ],
      }),
    );

    const result = await sessionDispatchesApi.get('ses_lead');
    expect(mockApiFetch).toHaveBeenCalledWith(
      sessionDispatchesPath('ses_lead'),
      { signal: undefined },
    );
    expect(result.available).toBe(true);
    expect(result.enabled).toBe(true);
    expect(result.line).toBe('Coordinating release train');
    expect(result.finished_more).toBe(3);
    expect(result.truncated).toBe(true);
    expect(result.rows).toEqual([
      {
        session_id: 'ses_child_1',
        title: 'PR C12 Summary Heads',
        title_source: null,
        state: 'go',
        state_at: '2026-12-21T01:00:00Z',
        line: 'Writing tests',
        line_at: '2026-12-21T00:58:00Z',
        asks_open: 1,
        blocked: false,
        under: ['s', 'g', 'd'],
        under_total: 10,
        under_counts: { s: 1, g: 2, b: 0, w: 0, d: 7 },
      },
      {
        // An empty title is no title: null, never the Session id.
        session_id: 'ses_child_2',
        title: null,
        title_source: null,
        state: 'done',
        state_at: '2026-12-21T00:30:00Z',
        line: null,
        line_at: null,
        asks_open: 0,
        blocked: false,
        under: ['g', 'd', 'd'],
        under_total: 3,
        under_counts: { s: 0, g: 1, b: 0, w: 0, d: 2 },
      },
    ]);
  });

  it('treats 404, 403, and { enabled: false } as unavailable and throws BoardFeedApiError on 500', async () => {
    mockApiFetch.mockResolvedValueOnce(jsonResponse({ error: 'not_found' }, 404));
    const r404 = await sessionDispatchesApi.get('ses_missing');
    expect(r404).toEqual({
      available: false,
      enabled: true,
      self: null,
      line: null,
      rows: [],
      finished_more: 0,
      truncated: false,
    });

    mockApiFetch.mockResolvedValueOnce(jsonResponse({ enabled: false }, 200));
    const rOff = await sessionDispatchesApi.get('ses_off');
    expect(rOff).toEqual({
      available: false,
      enabled: false,
      self: null,
      line: null,
      rows: [],
      finished_more: 0,
      truncated: false,
    });

    mockApiFetch.mockResolvedValueOnce(jsonResponse({ code: 'db_busy' }, 500));
    await expect(sessionDispatchesApi.get('ses_err')).rejects.toBeInstanceOf(BoardFeedApiError);
  });

  it('normalizes the E6 self block and warm blocked dots (b) in row under arrays', async () => {
    mockApiFetch.mockResolvedValueOnce(
      jsonResponse({
        self: {
          session_id: 'ses_target',
          title: 'Release Coordinator',
          state: 'go',
          state_at: '2026-12-21T01:15:00Z',
          blocked: false,
          title_source: 'deliberate',
          line: 'Running final release checks',
          line_at: '2026-12-21T01:12:00Z',
          dispatched_by_session_id: 'ses_root',
          dispatched_by_title: 'Product Lead',
        },
        line: null,
        finished_more: 0,
        truncated: false,
        rows: [
          {
            session_id: 'ses_sub',
            title: 'Signing check',
            state: 'wait',
            state_at: '2026-12-21T01:10:00Z',
            line: 'Waiting for passphrase',
            asks_open: 1,
            blocked: true,
            under: ['s', 'b', 'w', 'd'],
            under_total: 4,
          },
        ],
      }),
    );

    const res = await sessionDispatchesApi.get('ses_target');
    expect(res.available).toBe(true);
    expect(res.line).toBe('Running final release checks');
    expect(res.self).toEqual({
      session_id: 'ses_target',
      title: 'Release Coordinator',
      title_source: 'deliberate',
      state: 'go',
      state_at: '2026-12-21T01:15:00Z',
      blocked: false,
      line: 'Running final release checks',
      line_at: '2026-12-21T01:12:00Z',
      dispatched_by_session_id: 'ses_root',
      dispatched_by_title: 'Product Lead',
    });
    expect(res.rows[0]?.under).toEqual(['s', 'b', 'w', 'd']);
    expect(res.rows[0]?.under_counts).toEqual({ s: 1, g: 0, b: 1, w: 1, d: 1 });
  });
});

describe('useSessionDispatches', () => {
  beforeEach(() => {
    mockApiFetch.mockReset();
    mockConnectWorkbenchEvents.mockClear();
    mockDisconnect.mockClear();
    eventHandlers = null;
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    Object.defineProperty(document, 'hidden', { configurable: true, value: false });
  });

  it('makes zero reads and opens zero SSE subscriptions when the panel is closed (sessionId null)', () => {
    const principal = nextPrincipal();
    const { result, rerender } = renderHook(
      ({ sessionId, enabled }: { sessionId: string | null; enabled?: boolean }) =>
        useSessionDispatches(sessionId, { enabled }),
      {
        initialProps: { sessionId: null, enabled: true },
        wrapper: makeWrapper(true, true, principal),
      },
    );

    expect(result.current.available).toBe(false);
    expect(result.current.loading).toBe(false);
    expect(result.current.rows).toEqual([]);
    expect(mockApiFetch).not.toHaveBeenCalled();
    expect(mockConnectWorkbenchEvents).not.toHaveBeenCalled();

    // Also stays inert when explicitly disabled even with a sessionId.
    rerender({ sessionId: 'ses_a', enabled: false });
    expect(mockApiFetch).not.toHaveBeenCalled();
    expect(mockConnectWorkbenchEvents).not.toHaveBeenCalled();
  });

  it('reads on open, throttles SSE bursts with C10 ceiling, and makes no reads after closing', async () => {
    vi.useFakeTimers();
    const principal = nextPrincipal();
    mockApiFetch.mockImplementation(async () =>
      jsonResponse({
        line: 'Working on scale',
        rows: [
          {
            session_id: 'ses_sub_1',
            title: 'Subtask 1',
            state: 'go',
            state_at: '2026-12-21T01:00:00Z',
            line: null,
            asks_open: 0,
            blocked: false,
            under: [],
            under_total: 0,
            under_counts: { s: 0, g: 0, w: 0, d: 0 },
          },
        ],
        finished_more: 2,
        truncated: false,
      }),
    );

    const { result, rerender } = renderHook(
      ({ sessionId }: { sessionId: string | null }) =>
        useSessionDispatches(sessionId, { enabled: true }),
      {
        initialProps: { sessionId: 'ses_lead' as string | null },
        wrapper: makeWrapper(true, true, principal),
      },
    );

    // First read fires immediately on open.
    await act(async () => {
      await Promise.resolve();
    });
    expect(mockApiFetch).toHaveBeenCalledTimes(1);
    expect(result.current.available).toBe(true);
    expect(result.current.rows).toHaveLength(1);
    expect(result.current.finishedMore).toBe(2);
    expect(result.current.line).toBe('Working on scale');

    // Burst of 10 normal SSE events inside the 5 s window coalesces into 1 trailing read.
    act(() => {
      for (let i = 0; i < 10; i += 1) {
        eventHandlers?.onSessionStatus?.({ session_id: 'ses_sub_1', status: 'running' });
        eventHandlers?.onTurnStart?.({ session_id: 'ses_sub_1' });
      }
    });
    expect(mockApiFetch).toHaveBeenCalledTimes(1);

    await act(async () => {
      vi.advanceTimersByTime(BOARD_READ_THROTTLE_MS - 1);
      await Promise.resolve();
    });
    expect(mockApiFetch).toHaveBeenCalledTimes(1);

    await act(async () => {
      vi.advanceTimersByTime(1);
      await Promise.resolve();
    });
    expect(mockApiFetch).toHaveBeenCalledTimes(2);

    // Priority reconnect event respects bypass ceiling (1 s).
    act(() => {
      eventHandlers?.onConnected?.();
    });
    await act(async () => {
      await Promise.resolve();
    });
    expect(mockApiFetch).toHaveBeenCalledTimes(3);

    act(() => {
      eventHandlers?.onConnected?.();
    });
    expect(mockApiFetch).toHaveBeenCalledTimes(3);
    await act(async () => {
      vi.advanceTimersByTime(BOARD_READ_BYPASS_MS);
      await Promise.resolve();
    });
    expect(mockApiFetch).toHaveBeenCalledTimes(4);

    // Idle time produces zero polling reads.
    await act(async () => {
      vi.advanceTimersByTime(60_000);
      await Promise.resolve();
    });
    expect(mockApiFetch).toHaveBeenCalledTimes(4);

    // Closing the panel disconnects SSE and stops all reads.
    rerender({ sessionId: null });
    expect(mockDisconnect).toHaveBeenCalledTimes(1);
    expect(eventHandlers).toBeNull();
    expect(result.current.available).toBe(false);
    expect(result.current.rows).toEqual([]);
  });

  it('404 fallback turns available false and disconnects SSE without retrying', async () => {
    const principal = nextPrincipal();
    mockApiFetch.mockResolvedValueOnce(jsonResponse({ error: 'not_found' }, 404));

    const { result } = renderHook(() => useSessionDispatches('ses_404', { enabled: true }), {
      wrapper: makeWrapper(true, true, principal),
    });

    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(result.current.available).toBe(false);
    expect(result.current.rows).toEqual([]);
    expect(mockDisconnect).toHaveBeenCalledTimes(1);
    expect(eventHandlers).toBeNull();
  });

  it('preserves the last snapshot on transient fetch errors', async () => {
    const principal = nextPrincipal();
    mockApiFetch
      .mockResolvedValueOnce(
        jsonResponse({
          line: 'Snapshot line',
          rows: [
            {
              session_id: 'ses_keep',
              title: 'Keep Me',
              state: 'wait',
              state_at: '2026-12-21T01:00:00Z',
              line: null,
              asks_open: 0,
              blocked: false,
              under: [],
              under_total: 0,
              under_counts: { s: 0, g: 0, w: 0, d: 0 },
            },
          ],
          finished_more: 1,
          truncated: false,
        }),
      )
      .mockResolvedValueOnce(jsonResponse({ code: 'server_error' }, 500));

    const { result } = renderHook(() => useSessionDispatches('ses_err_keep', { enabled: true }), {
      wrapper: makeWrapper(true, true, principal),
    });

    await waitFor(() => expect(result.current.rows).toHaveLength(1));

    await act(async () => {
      await result.current.refresh();
    });

    expect(result.current.available).toBe(true);
    expect(result.current.line).toBe('Snapshot line');
    expect(result.current.rows.map((r) => r.session_id)).toEqual(['ses_keep']);
    expect(result.current.finishedMore).toBe(1);
  });

  it('does not flash previous Session rows when switching sessionId', async () => {
    const principal = nextPrincipal();
    let resolveSecond: ((res: Response) => void) | null = null;
    mockApiFetch
      .mockResolvedValueOnce(
        jsonResponse({
          line: 'First line',
          rows: [
            {
              session_id: 'ses_from_first',
              title: 'From First',
              state: 'go',
              state_at: '2026-12-21T01:00:00Z',
              line: null,
              asks_open: 0,
              blocked: false,
              under: [],
              under_total: 0,
              under_counts: { s: 0, g: 0, w: 0, d: 0 },
            },
          ],
          finished_more: 0,
          truncated: false,
        }),
      )
      .mockImplementationOnce(
        () =>
          new Promise<Response>((resolve) => {
            resolveSecond = resolve;
          }),
      );

    const { result, rerender } = renderHook(
      ({ sessionId }: { sessionId: string | null }) =>
        useSessionDispatches(sessionId, { enabled: true }),
      {
        initialProps: { sessionId: 'ses_first' as string | null },
        wrapper: makeWrapper(true, true, principal),
      },
    );

    await waitFor(() => expect(result.current.rows).toHaveLength(1));

    rerender({ sessionId: 'ses_second' });
    // Immediately clean while loading second Session: never leaks ses_first's rows.
    expect(result.current.rows).toEqual([]);
    expect(result.current.available).toBe(false);

    await act(async () => {
      resolveSecond?.(
        jsonResponse({
          line: 'Second line',
          rows: [
            {
              session_id: 'ses_from_second',
              title: 'From Second',
              state: 'done',
              state_at: '2026-12-21T01:00:00Z',
              line: null,
              asks_open: 0,
              blocked: false,
              under: [],
              under_total: 0,
              under_counts: { s: 0, g: 0, w: 0, d: 0 },
            },
          ],
          finished_more: 0,
          truncated: false,
        }),
      );
      await Promise.resolve();
    });

    await waitFor(() => expect(result.current.rows[0]?.session_id).toBe('ses_from_second'));
    expect(result.current.line).toBe('Second line');
  });

  it('defers SSE reads while document is hidden and performs 1 catch-up read when visible', async () => {
    const principal = nextPrincipal();
    mockApiFetch.mockImplementation(async () =>
      jsonResponse({
        line: null,
        rows: [],
        finished_more: 0,
        truncated: false,
      }),
    );

    renderHook(() => useSessionDispatches('ses_vis', { enabled: true }), {
      wrapper: makeWrapper(true, true, principal),
    });

    await waitFor(() => expect(mockApiFetch).toHaveBeenCalledTimes(1));

    Object.defineProperty(document, 'hidden', { configurable: true, value: true });
    act(() => {
      document.dispatchEvent(new Event('visibilitychange'));
      eventHandlers?.onTurnEnd?.({ session_id: 'ses_vis' });
      eventHandlers?.onSessionStatus?.({ session_id: 'ses_vis', status: 'idle' });
    });
    expect(mockApiFetch).toHaveBeenCalledTimes(1);

    Object.defineProperty(document, 'hidden', { configurable: true, value: false });
    act(() => {
      document.dispatchEvent(new Event('visibilitychange'));
    });

    await waitFor(() => expect(mockApiFetch).toHaveBeenCalledTimes(2));
  });
});
