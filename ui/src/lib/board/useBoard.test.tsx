// @vitest-environment jsdom
import type { ReactNode } from 'react';
import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { WorkbenchEventHandlers } from '@/context/ApiContext';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import { RouteSurfaceActiveContext } from '@/lib/routeSurfaceActivity';
import {
  normalizeSessionInfo,
  OWNER_INSTANCE_CAPABILITIES,
} from '@/lib/sessionInfo';

import { boardFeedApi, BoardFeedApiError } from './boardFeed';
import { notifyLocalEnvelopeMutation } from './envelopesApi';
import { BOARD_READ_BYPASS_MS, BOARD_READ_THROTTLE_MS } from './readThrottle';
import { useBoard } from './useBoard';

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

function makeWrapper(sessionWhiteboard: boolean, routeActive = true) {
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
          }}
        >
          {children}
        </InstanceAuthorizationContext.Provider>
      </RouteSurfaceActiveContext.Provider>
    );
  };
}

function setDocumentHidden(hidden: boolean) {
  Object.defineProperty(document, 'hidden', { configurable: true, value: hidden });
  document.dispatchEvent(new Event('visibilitychange'));
}

async function flushMicrotasks() {
  await Promise.resolve();
  await Promise.resolve();
  await Promise.resolve();
}

describe('session_whiteboard normalization', () => {
  it('defaults to false/absent and preserves explicit true on local and authorized remote sessions', () => {
    const localOff = normalizeSessionInfo({ remote: false });
    expect(localOff.remote === false && localOff.session_whiteboard).toBeUndefined();

    const localOn = normalizeSessionInfo({ remote: false, session_whiteboard: true });
    expect(localOn.remote === false && localOn.session_whiteboard).toBe(true);

    const remoteOn = normalizeSessionInfo({
      remote: true,
      authenticated: true,
      email: 'owner@example.com',
      authorization_state: 'current',
      instance_role: 'owner',
      capabilities: OWNER_INSTANCE_CAPABILITIES,
      session_whiteboard: true,
    });
    expect(
      remoteOn.remote &&
        remoteOn.authenticated &&
        remoteOn.authorization_state === 'current' &&
        remoteOn.session_whiteboard,
    ).toBe(true);
  });
});

describe('boardFeedApi', () => {
  beforeEach(() => {
    mockApiFetch.mockReset();
  });

  it('normalizes valid bots and sessions including blocked boolean and asks_open count (default 0) and drops malformed entries', async () => {
    mockApiFetch.mockResolvedValueOnce(
      jsonResponse({
        enabled: true,
        bots: [
          { handle: 'pm', name: '产品经理', sentence: '在带 2.5' },
          { handle: 'cso', name: '首席安全官', sentence: null },
          { handle: '', name: 'invalid' },
        ],
        sessions: [
          {
            session_id: 'ses_1',
            title: '安装包签名',
            lane_bot_handle: 'pm',
            dispatched_by_title: '发布负责人',
            state: 'wait',
            state_source: 'digest',
            state_at: '2026-12-20T10:00:00Z',
            line: '流程跑通',
            line_at: '2026-12-20T09:58:00Z',
            title_source: 'deliberate',
            waits_on: null,
            blocked: true,
            asks_open: 2,
          },
          {
            session_id: 'ses_2',
            title: '搜索改造',
            lane_bot_handle: 'pm',
            state: 'go',
            state_source: 'system',
            state_at: '2026-12-20T10:05:00Z',
            line: null,
            waits_on: null,
            blocked: false,
            // asks_open omitted -> tolerantly normalized to 0 (pre-E4 wire compatibility).
          },
          {
            // No title (E7 sends null): stays null for the display helper, never the Session id.
            session_id: 'ses_3',
            title: null,
            title_source: null,
            lane_bot_handle: 'cso',
            state: 'done',
            state_at: '2026-12-20T10:06:00Z',
            asks_open: -3,
          },
          {
            session_id: 'ses_bad_state',
            title: 'Bad',
            lane_bot_handle: 'pm',
            state: 'unknown',
          },
        ],
      }),
    );

    const result = await boardFeedApi.get();
    expect(result.enabled).toBe(true);
    expect(result.total).toBeUndefined();
    expect(result.omitted).toBe(0);
    expect(result.truncated).toBe(false);
    expect(result.omitted_by_state).toBeUndefined();
    expect(result.bots).toEqual([
      { handle: 'pm', name: '产品经理', sentence: '在带 2.5' },
      { handle: 'cso', name: '首席安全官', sentence: null },
    ]);
    expect(result.sessions).toEqual([
      {
        session_id: 'ses_1',
        title: '安装包签名',
        title_source: 'deliberate',
        lane_bot_handle: 'pm',
        dispatched_by_title: '发布负责人',
        state: 'wait',
        state_source: 'digest',
        state_at: '2026-12-20T10:00:00Z',
        line: '流程跑通',
        line_at: '2026-12-20T09:58:00Z',
        waits_on: null,
        blocked: true,
        asks_open: 2,
        under: [],
        under_total: 0,
        under_counts: { s: 0, g: 0, b: 0, w: 0, d: 0 },
        risen: false,
        synthesized: false,
      },
      {
        session_id: 'ses_2',
        title: '搜索改造',
        title_source: null,
        lane_bot_handle: 'pm',
        dispatched_by_title: null,
        state: 'go',
        state_source: 'system',
        state_at: '2026-12-20T10:05:00Z',
        line: null,
        line_at: null,
        waits_on: null,
        blocked: false,
        asks_open: 0,
        under: [],
        under_total: 0,
        under_counts: { s: 0, g: 0, b: 0, w: 0, d: 0 },
        risen: false,
        synthesized: false,
      },
      {
        session_id: 'ses_3',
        title: null,
        title_source: null,
        lane_bot_handle: 'cso',
        dispatched_by_title: null,
        state: 'done',
        state_source: 'system',
        state_at: '2026-12-20T10:06:00Z',
        line: null,
        line_at: null,
        waits_on: null,
        blocked: false,
        asks_open: 0,
        under: [],
        under_total: 0,
        under_counts: { s: 0, g: 0, b: 0, w: 0, d: 0 },
        risen: false,
        synthesized: false,
      },
    ]);
  });

  it('tolerantly normalizes partial, capped, risen, synthesized, and top-level scale fields', async () => {
    const raw75 = ['s', 'g', 'b', 'w', ...Array.from({ length: 71 }, () => 'd')];
    mockApiFetch.mockResolvedValueOnce(
      jsonResponse({
        enabled: true,
        total: 331,
        omitted: 12,
        truncated: true,
        // E7 adds `b` (blocked waits, their own cut class) beside the four old keys.
        omitted_by_state: { stuck: 0, go: 1, b: 3, wait: 2, done: 9 },
        bots: [{ handle: 'pm', name: '产品经理', sentence: null }],
        sessions: [
          {
            // Partial: under has invalid entries mixed in, under_counts omits w/d, under_total absent.
            session_id: 'ses_partial',
            title: '部分字段',
            lane_bot_handle: 'pm',
            state: 'go',
            under: ['s', 'invalid', 'g', null, 'b', 42, 'd'],
            under_counts: { s: 2, g: -4 },
            risen: true,
            dispatched_by_title: '发布负责人',
          },
          {
            // Capped at 60 dots with explicit uncapped under_counts + under_total, plus synthesized flag.
            session_id: 'ses_capped',
            title: '大批派出',
            lane_bot_handle: 'pm',
            state: 'done',
            under: raw75,
            under_total: 239,
            under_counts: { s: 1, g: 2, w: 3, d: 233 },
            synthesized: true,
          },
          {
            // Capped > 60 without under_counts/under_total: derives uncapped counts from raw valid array before slicing.
            session_id: 'ses_capped_derived',
            title: '无计数字段',
            lane_bot_handle: 'pm',
            state: 'go',
            under: raw75,
          },
        ],
      }),
    );

    const result = await boardFeedApi.get();
    expect(result.total).toBe(331);
    expect(result.omitted).toBe(12);
    expect(result.truncated).toBe(true);
    expect(result.omitted_by_state).toEqual({ stuck: 0, go: 1, b: 3, wait: 2, done: 9 });

    expect(result.sessions[0]).toMatchObject({
      session_id: 'ses_partial',
      under: ['s', 'g', 'b', 'd'],
      // s=2 explicit, g=-4 -> 0, b/w/d fall back to the letters ('b' is its own count).
      under_counts: { s: 2, g: 0, b: 1, w: 0, d: 1 },
      under_total: 4,
      risen: true,
      dispatched_by_title: '发布负责人',
      synthesized: false,
    });

    expect(result.sessions[1]).toMatchObject({
      session_id: 'ses_capped',
      under_total: 239,
      // An explicit pre-E7 `w` included the stopped Session ('b' in the letters): taken out of it.
      under_counts: { s: 1, g: 2, b: 1, w: 2, d: 233 },
      risen: false,
      synthesized: true,
    });
    expect(result.sessions[1]!.under).toHaveLength(60);

    expect(result.sessions[2]).toMatchObject({
      session_id: 'ses_capped_derived',
      under_total: 75,
      under_counts: { s: 1, g: 1, b: 1, w: 1, d: 71 },
    });
    expect(result.sessions[2]!.under).toHaveLength(60);
  });

  it('keeps an explicit E7 under_counts b apart from w and counts it into under_total', async () => {
    mockApiFetch.mockResolvedValueOnce(
      jsonResponse({
        enabled: true,
        bots: [{ handle: 'pm', name: '产品经理', sentence: null }],
        sessions: [
          {
            session_id: 'ses_e7',
            title: '派出了一批',
            title_source: 'goal',
            lane_bot_handle: 'pm',
            state: 'go',
            under: ['s', 'g', 'b', 'b', 'w', 'd'],
            under_counts: { s: 1, g: 1, b: 2, w: 1, d: 1 },
          },
        ],
      }),
    );
    const result = await boardFeedApi.get();
    expect(result.sessions[0]).toMatchObject({
      title: '派出了一批',
      title_source: 'goal',
      under: ['s', 'g', 'b', 'b', 'w', 'd'],
      under_counts: { s: 1, g: 1, b: 2, w: 1, d: 1 },
      under_total: 6,
    });
  });

  it('drops negative or non-finite top-level total/omitted cleanly', async () => {
    mockApiFetch.mockResolvedValueOnce(
      jsonResponse({
        enabled: true,
        total: -5,
        omitted: -2,
        truncated: 'yes',
        omitted_by_state: {},
        bots: [],
        sessions: [],
      }),
    );
    const result = await boardFeedApi.get();
    expect(result.total).toBeUndefined();
    expect(result.omitted).toBe(0);
    expect(result.truncated).toBe(false);
    expect(result.omitted_by_state).toBeUndefined();
  });

  it('throws BoardFeedApiError on server 500', async () => {
    mockApiFetch.mockResolvedValueOnce(jsonResponse({ code: 'db_locked' }, 500));
    await expect(boardFeedApi.get()).rejects.toThrow(BoardFeedApiError);
  });
});

describe('useBoard', () => {
  beforeEach(() => {
    eventHandlers = null;
    mockApiFetch.mockReset();
    mockConnectWorkbenchEvents.mockClear();
    mockDisconnect.mockClear();
  });

  afterEach(() => {
    setDocumentHidden(false);
    cleanup();
    vi.useRealTimers();
  });

  it('stays completely inert with zero requests and zero SSE subscriptions when session-whiteboard is off', () => {
    const { result } = renderHook(() => useBoard(), { wrapper: makeWrapper(false) });
    expect(result.current.enabled).toBe(false);
    expect(result.current.bots).toEqual([]);
    expect(result.current.sessions).toEqual([]);
    expect(mockApiFetch).not.toHaveBeenCalled();
    expect(mockConnectWorkbenchEvents).not.toHaveBeenCalled();
  });

  it.each([
    ['404', jsonResponse({ error: 'not_found' }, 404)],
    ['403', jsonResponse({ error: 'forbidden' }, 403)],
    ['enabled:false', jsonResponse({ enabled: false, bots: [], sessions: [] }, 200)],
  ])('treats %s from GET /api/board as off and disconnects SSE', async (_label, response) => {
    mockApiFetch.mockResolvedValueOnce(response);

    const { result } = renderHook(() => useBoard(), { wrapper: makeWrapper(true) });
    await waitFor(() => expect(mockDisconnect).toHaveBeenCalledTimes(1));
    expect(mockApiFetch).toHaveBeenCalledWith('/api/board', expect.anything());
    expect(result.current.enabled).toBe(false);
    expect(eventHandlers).toBeNull();
    expect(mockApiFetch).toHaveBeenCalledTimes(1);
  });

  it('loads data when sessionWhiteboard is true and refreshes when a session starts running or changes state (within the 5 s ceiling)', async () => {
    vi.useFakeTimers();
    mockApiFetch
      .mockResolvedValueOnce(
        jsonResponse({
          enabled: true,
          bots: [{ handle: 'pm', name: '产品经理', sentence: '在带 2.5' }],
          sessions: [],
        }),
      )
      .mockResolvedValueOnce(
        jsonResponse({
          enabled: true,
          bots: [{ handle: 'pm', name: '产品经理', sentence: '开始跑了' }],
          sessions: [
            {
              session_id: 'ses_go',
              title: '搜索改造',
              lane_bot_handle: 'pm',
              dispatched_by_title: null,
              state: 'go',
              state_source: 'system',
              state_at: '2026-12-20T12:00:00Z',
              line: null,
              waits_on: null,
              blocked: false,
            },
          ],
        }),
      )
      .mockResolvedValueOnce(
        jsonResponse({
          enabled: true,
          bots: [{ handle: 'pm', name: '产品经理', sentence: '刚更新' }],
          sessions: [
            {
              session_id: 'ses_go',
              title: '搜索改造',
              lane_bot_handle: 'pm',
              dispatched_by_title: null,
              state: 'done',
              state_source: 'system',
              state_at: '2026-12-20T12:05:00Z',
              line: null,
              waits_on: null,
              blocked: false,
            },
          ],
        }),
      );

    const { result } = renderHook(() => useBoard(), { wrapper: makeWrapper(true) });
    await act(flushMicrotasks);
    expect(result.current.enabled).toBe(true);
    expect(result.current.bots[0]!.sentence).toBe('在带 2.5');
    expect(result.current.sessions).toHaveLength(0);

    // Scheduled / background turn start or status transition coalesces to the 5 s trailing ceiling.
    act(() => {
      eventHandlers?.onSessionStatus?.({ session_id: 'ses_go', agent_status: 'running' });
    });
    expect(mockApiFetch).toHaveBeenCalledTimes(1);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(BOARD_READ_THROTTLE_MS);
    });
    expect(result.current.sessions[0]?.state).toBe('go');
    expect(result.current.bots[0]!.sentence).toBe('开始跑了');

    act(() => {
      eventHandlers?.onTurnStart?.({ session_id: 'ses_go' });
    });
    expect(mockApiFetch).toHaveBeenCalledTimes(2);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(BOARD_READ_THROTTLE_MS);
    });
    expect(result.current.sessions[0]?.state).toBe('done');
    expect(result.current.bots[0]!.sentence).toBe('刚更新');
  });

  it('caps a burst of 50 SSE events in 3 s to 1 immediate + 1 trailing read and rate-limits bypasses to 1 per 1 s', async () => {
    vi.useFakeTimers();
    mockApiFetch.mockImplementation(() =>
      Promise.resolve(
        jsonResponse({
          enabled: true,
          bots: [{ handle: 'pm', name: '产品经理', sentence: '在带 2.5' }],
          sessions: [],
        }),
      ),
    );

    renderHook(() => useBoard(), { wrapper: makeWrapper(true) });
    await act(flushMicrotasks);
    expect(mockApiFetch).toHaveBeenCalledTimes(1);

    // 50 SSE events spread across 3 s right after initial read: 0 extra reads during the burst, 1 trailing at 5 s.
    for (let i = 0; i < 50; i += 1) {
      await act(async () => {
        eventHandlers?.onSessionActivity?.({ session_id: `ses_${i}` } as never);
        await vi.advanceTimersByTimeAsync(60);
      });
    }
    expect(mockApiFetch).toHaveBeenCalledTimes(1);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(BOARD_READ_THROTTLE_MS - 3_000 - 1);
    });
    expect(mockApiFetch).toHaveBeenCalledTimes(1);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(mockApiFetch).toHaveBeenCalledTimes(2);

    // After idle > 5 s, a second 50-event burst in 3 s makes 1 immediate + 1 trailing read (total +2 -> 4).
    await act(async () => {
      await vi.advanceTimersByTimeAsync(BOARD_READ_THROTTLE_MS);
    });
    for (let i = 0; i < 50; i += 1) {
      await act(async () => {
        eventHandlers?.onRunsUpdated?.();
        await vi.advanceTimersByTimeAsync(60);
      });
    }
    expect(mockApiFetch).toHaveBeenCalledTimes(3);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(BOARD_READ_THROTTLE_MS);
    });
    expect(mockApiFetch).toHaveBeenCalledTimes(4);

    // Local mutations / reconnect / auth change bypass the 5 s ceiling at most once per 1 s.
    await act(async () => {
      notifyLocalEnvelopeMutation({ messageId: 'm1', action: 'dismiss' });
      await flushMicrotasks();
    });
    expect(mockApiFetch).toHaveBeenCalledTimes(5);

    await act(async () => {
      notifyLocalEnvelopeMutation({ messageId: 'm1', action: 'reopen' });
      eventHandlers?.onConnected?.();
      await vi.advanceTimersByTimeAsync(BOARD_READ_BYPASS_MS - 1);
    });
    expect(mockApiFetch).toHaveBeenCalledTimes(5);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(mockApiFetch).toHaveBeenCalledTimes(6);
  });

  it('skips reads while document is hidden or route surface is inactive and runs exactly 1 catch-up read on return if events arrived', async () => {
    vi.useFakeTimers();
    mockApiFetch.mockImplementation(() =>
      Promise.resolve(
        jsonResponse({
          enabled: true,
          bots: [{ handle: 'pm', name: '产品经理', sentence: null }],
          sessions: [],
        }),
      ),
    );

    let routeActive = true;
    const { rerender } = renderHook(() => useBoard(), {
      wrapper: ({ children }: { children: ReactNode }) => (
        <RouteSurfaceActiveContext.Provider value={routeActive}>
          <InstanceAuthorizationContext.Provider
            value={{
              remote: false,
              instanceKind: null,
              instanceRole: 'owner',
              capabilities: OWNER_INSTANCE_CAPABILITIES,
              sessionWhiteboard: true,
            }}
          >
            {children}
          </InstanceAuthorizationContext.Provider>
        </RouteSurfaceActiveContext.Provider>
      ),
    });
    await act(flushMicrotasks);
    expect(mockApiFetch).toHaveBeenCalledTimes(1);

    // Hidden tab: 20 events over 10 s -> 0 reads.
    act(() => setDocumentHidden(true));
    for (let i = 0; i < 20; i += 1) {
      await act(async () => {
        eventHandlers?.onTurnEnd?.({ session_id: 'ses_1' } as never);
        await vi.advanceTimersByTimeAsync(500);
      });
    }
    expect(mockApiFetch).toHaveBeenCalledTimes(1);

    // Becoming visible again -> exactly 1 catch-up read.
    await act(async () => {
      setDocumentHidden(false);
      await flushMicrotasks();
    });
    expect(mockApiFetch).toHaveBeenCalledTimes(2);

    // Hide and return with NO events -> 0 extra reads.
    act(() => setDocumentHidden(true));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(BOARD_READ_THROTTLE_MS);
      setDocumentHidden(false);
      await flushMicrotasks();
    });
    expect(mockApiFetch).toHaveBeenCalledTimes(2);

    // Route surface inactive (e.g. Settings open over Workbench): events produce 0 reads.
    routeActive = false;
    rerender();
    for (let i = 0; i < 10; i += 1) {
      await act(async () => {
        eventHandlers?.onSessionStatus?.({ session_id: 'ses_1', agent_status: 'running' });
        await vi.advanceTimersByTimeAsync(1_000);
      });
    }
    expect(mockApiFetch).toHaveBeenCalledTimes(2);

    // Route surface active again -> exactly 1 catch-up read.
    routeActive = true;
    rerender();
    await act(flushMicrotasks);
    expect(mockApiFetch).toHaveBeenCalledTimes(3);
  });

  it('shares one GET /api/board request and one SSE subscription across multiple simultaneous useBoard consumers', async () => {
    mockApiFetch.mockResolvedValueOnce(
      jsonResponse({
        enabled: true,
        bots: [{ handle: 'pm', name: '产品经理', sentence: '共享读' }],
        sessions: [],
      }),
    );

    const { result } = renderHook(
      () => ({ first: useBoard(), second: useBoard() }),
      { wrapper: makeWrapper(true) },
    );

    await waitFor(() => expect(result.current.first.enabled).toBe(true));
    expect(result.current.second.enabled).toBe(true);
    expect(result.current.second.bots[0]?.sentence).toBe('共享读');
    expect(mockApiFetch).toHaveBeenCalledTimes(1);
    expect(mockConnectWorkbenchEvents).toHaveBeenCalledTimes(1);
  });

  it('retries discovery on reconnect after an initial transient 503', async () => {
    mockApiFetch
      .mockResolvedValueOnce(jsonResponse({ error: 'unavailable' }, 503))
      .mockResolvedValueOnce(
        jsonResponse({
          enabled: true,
          bots: [{ handle: 'pm', name: '产品经理', sentence: null }],
          sessions: [],
        }),
      );

    const { result } = renderHook(() => useBoard(), { wrapper: makeWrapper(true) });
    await waitFor(() => expect(mockApiFetch).toHaveBeenCalledTimes(1));
    expect(result.current.enabled).toBe(false);

    act(() => {
      eventHandlers?.onConnected?.();
    });

    await waitFor(() => expect(result.current.enabled).toBe(true));
    expect(result.current.bots).toHaveLength(1);
  });

  it('exposes top-level total, omitted, truncated, and omittedByState from GET /api/board', async () => {
    mockApiFetch.mockResolvedValueOnce(
      jsonResponse({
        enabled: true,
        total: 331,
        omitted: 5,
        truncated: true,
        omitted_by_state: { stuck: 0, go: 0, wait: 1, done: 4 },
        bots: [{ handle: 'pm', name: '产品经理', sentence: null }],
        sessions: [],
      }),
    );

    const { result } = renderHook(() => useBoard(), { wrapper: makeWrapper(true) });
    await waitFor(() => expect(result.current.enabled).toBe(true));
    expect(result.current.total).toBe(331);
    expect(result.current.omitted).toBe(5);
    expect(result.current.truncated).toBe(true);
    expect(result.current.omittedByState).toEqual({ stuck: 0, go: 0, wait: 1, done: 4, b: 0 });
  });
});
