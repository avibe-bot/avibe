// @vitest-environment jsdom
import type { ReactNode } from 'react';
import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { WorkbenchEventHandlers } from '@/context/ApiContext';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import {
  normalizeSessionInfo,
  OWNER_INSTANCE_CAPABILITIES,
} from '@/lib/sessionInfo';

import { boardFeedApi, BoardFeedApiError } from './boardFeed';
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

function makeWrapper(sessionWhiteboard: boolean) {
  return function Wrapper({ children }: { children: ReactNode }) {
    return (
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
    );
  };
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
            session_id: 'ses_3',
            title: '巡检',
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
    expect(result.bots).toEqual([
      { handle: 'pm', name: '产品经理', sentence: '在带 2.5' },
      { handle: 'cso', name: '首席安全官', sentence: null },
    ]);
    expect(result.sessions).toEqual([
      {
        session_id: 'ses_1',
        title: '安装包签名',
        lane_bot_handle: 'pm',
        dispatched_by_title: '发布负责人',
        state: 'wait',
        state_source: 'digest',
        state_at: '2026-12-20T10:00:00Z',
        line: '流程跑通',
        waits_on: null,
        blocked: true,
        asks_open: 2,
      },
      {
        session_id: 'ses_2',
        title: '搜索改造',
        lane_bot_handle: 'pm',
        dispatched_by_title: null,
        state: 'go',
        state_source: 'system',
        state_at: '2026-12-20T10:05:00Z',
        line: null,
        waits_on: null,
        blocked: false,
        asks_open: 0,
      },
      {
        session_id: 'ses_3',
        title: '巡检',
        lane_bot_handle: 'cso',
        dispatched_by_title: null,
        state: 'done',
        state_source: 'system',
        state_at: '2026-12-20T10:06:00Z',
        line: null,
        waits_on: null,
        blocked: false,
        asks_open: 0,
      },
    ]);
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
    cleanup();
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

  it('loads data when sessionWhiteboard is true and refreshes when a session starts running or changes state', async () => {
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
    await waitFor(() => expect(result.current.enabled).toBe(true));
    expect(result.current.bots[0]!.sentence).toBe('在带 2.5');
    expect(result.current.sessions).toHaveLength(0);

    // Scheduled / background turn start or status transition refreshes immediately.
    act(() => {
      eventHandlers?.onSessionStatus?.({ session_id: 'ses_go', agent_status: 'running' });
    });
    await waitFor(() => expect(result.current.sessions[0]?.state).toBe('go'));
    expect(result.current.bots[0]!.sentence).toBe('开始跑了');

    act(() => {
      eventHandlers?.onTurnStart?.({ session_id: 'ses_go' });
    });
    await waitFor(() => expect(result.current.sessions[0]?.state).toBe('done'));
    expect(result.current.bots[0]!.sentence).toBe('刚更新');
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
});
