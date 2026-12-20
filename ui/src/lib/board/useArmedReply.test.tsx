// @vitest-environment jsdom
import { act, renderHook, waitFor } from '@testing-library/react';
import type * as React from 'react';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { WorkbenchEventHandlers } from '@/context/ApiContext';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import { OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';

import {
  createBoardReplyLocationState,
  sessionDraftReplyCache,
  useArmedReply,
  useAsks,
  type EnvelopeRow,
  type UseArmedReplyOptions,
} from './index';
import { REPLY_CLOSED_NOTICE_MS } from './useArmedReply';

const mockApiFetch = vi.hoisted(() => vi.fn());
let capturedEvents: WorkbenchEventHandlers | null = null;
const mockConnectWorkbenchEvents = vi.hoisted(() =>
  vi.fn((handlers: WorkbenchEventHandlers) => {
    capturedEvents = handlers;
    return () => {
      if (capturedEvents === handlers) capturedEvents = null;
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

const REV = 'b'.repeat(64);

function makeRow(overrides: Partial<EnvelopeRow> = {}): EnvelopeRow {
  return {
    message_id: 'm2',
    session_id: 'ses_pm',
    session_title: null,
    lane_bot_handle: 'pm',
    bot_handle: 'pm',
    dispatched_by_session_id: null,
    dispatched_by_title: null,
    subject: '2.4 的更新公告写哪几项',
    expects: 'reply',
    when: 'whenever',
    created_at: '2026-12-20T10:00:00Z',
    answered_at: null,
    buttons: [],
    chosen: null,
    revision: REV,
    ...overrides,
  };
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function renderArmedReply(
  options: UseArmedReplyOptions,
  initialEntry: string | { pathname: string; search?: string; state?: unknown },
) {
  let latestLocation: ReturnType<typeof useLocation> | null = null;
  function Probe() {
    latestLocation = useLocation();
    return null;
  }
  const wrapper = ({ children }: { children: React.ReactNode }) => (
    <MemoryRouter initialEntries={[initialEntry]}>
      <Routes>
        <Route
          path="/chat/:sessionId"
          element={
            <>
              <Probe />
              {children}
            </>
          }
        />
      </Routes>
    </MemoryRouter>
  );
  const hook = renderHook((props: UseArmedReplyOptions) => useArmedReply(props), {
    initialProps: options,
    wrapper,
  });
  return { ...hook, getLocation: () => latestLocation };
}

describe('useArmedReply', () => {
  beforeEach(() => {
    mockApiFetch.mockReset();
    mockConnectWorkbenchEvents.mockClear();
    capturedEvents = null;
    sessionDraftReplyCache.reopen();
    sessionDraftReplyCache.clear('ses_pm');
    sessionDraftReplyCache.clear('ses_other');
    window.localStorage.clear();
  });

  afterEach(() => {
    sessionDraftReplyCache.clear('ses_pm');
    sessionDraftReplyCache.clear('ses_other');
    window.localStorage.clear();
  });

  it('arms from router state, persists to draft cache, and strips boardReply from location state while keeping ?msg=', async () => {
    const row = makeRow();
    mockApiFetch.mockResolvedValue(jsonResponse({ enabled: true, rows: [row], truncated: false }));

    const { result, getLocation } = renderArmedReply(
      { sessionId: 'ses_pm', enabled: true, writable: true },
      { pathname: '/chat/ses_pm', search: '?msg=m2', state: createBoardReplyLocationState(row) },
    );

    expect(result.current.armedReply).toEqual({
      sessionId: 'ses_pm',
      messageId: 'm2',
      subject: row.subject,
      revision: REV,
    });
    expect(sessionDraftReplyCache.read('ses_pm')).toEqual(result.current.armedReply);

    await waitFor(() => {
      expect(getLocation()?.state).toBeNull();
      expect(getLocation()?.search).toBe('?msg=m2');
    });
    await waitFor(() => {
      expect(mockApiFetch).toHaveBeenCalledWith('/api/inbox/envelopes', expect.anything());
    });
    expect(result.current.armedReply?.messageId).toBe('m2');
  });

  it('does NOT arm on direct visit or reload at ?msg= without router state or persisted draft', () => {
    const row = makeRow();
    mockApiFetch.mockResolvedValue(jsonResponse({ enabled: true, rows: [row], truncated: false }));

    const { result } = renderArmedReply(
      { sessionId: 'ses_pm', enabled: true, writable: true },
      '/chat/ses_pm?msg=m2',
    );

    expect(result.current.armedReply).toBeNull();
    // Inert when nothing is armed: zero fetches and zero SSE subscriptions.
    expect(mockApiFetch).not.toHaveBeenCalled();
    expect(mockConnectWorkbenchEvents).not.toHaveBeenCalled();
  });

  it('is completely inert when board is disabled (enabled=false)', () => {
    const row = makeRow();
    const { result } = renderArmedReply(
      { sessionId: 'ses_pm', enabled: false, writable: true },
      { pathname: '/chat/ses_pm', search: '?msg=m2', state: createBoardReplyLocationState(row) },
    );

    expect(result.current.armedReply).toBeNull();
    expect(sessionDraftReplyCache.read('ses_pm')).toBeNull();
    expect(mockApiFetch).not.toHaveBeenCalled();
    expect(mockConnectWorkbenchEvents).not.toHaveBeenCalled();
  });

  it('stays with the unsent draft across remounts and clears permanently on dismiss (x)', async () => {
    const row = makeRow();
    mockApiFetch.mockResolvedValue(jsonResponse({ enabled: true, rows: [row], truncated: false }));

    const first = renderArmedReply(
      { sessionId: 'ses_pm', enabled: true, writable: true },
      { pathname: '/chat/ses_pm', search: '?msg=m2', state: createBoardReplyLocationState(row) },
    );
    expect(first.result.current.armedReply?.messageId).toBe('m2');
    first.unmount();

    // Reopening the chat without location state restores the unsent draft's reply chip.
    const second = renderArmedReply(
      { sessionId: 'ses_pm', enabled: true, writable: true },
      '/chat/ses_pm',
    );
    expect(second.result.current.armedReply?.messageId).toBe('m2');

    // Clicking × clears both live state and draft persistence.
    act(() => {
      second.result.current.dismissReply();
    });
    expect(second.result.current.armedReply).toBeNull();
    expect(sessionDraftReplyCache.read('ses_pm')).toBeNull();
    second.unmount();

    // Reloading at ?msg=m2 after × does NOT re-arm.
    const third = renderArmedReply(
      { sessionId: 'ses_pm', enabled: true, writable: true },
      '/chat/ses_pm?msg=m2',
    );
    expect(third.result.current.armedReply).toBeNull();
  });

  it('drops the chip automatically when the ask is closed or answered meanwhile', async () => {
    const row = makeRow();
    mockApiFetch
      .mockResolvedValueOnce(jsonResponse({ enabled: true, rows: [row], truncated: false }))
      .mockResolvedValueOnce(
        jsonResponse({
          enabled: true,
          rows: [{ ...row, answered_at: '2026-12-20T12:00:00Z', chosen: '做' }],
          truncated: false,
        }),
      );

    const { result } = renderArmedReply(
      { sessionId: 'ses_pm', enabled: true, writable: true },
      { pathname: '/chat/ses_pm', search: '?msg=m2', state: createBoardReplyLocationState(row) },
    );

    await waitFor(() => expect(mockApiFetch).toHaveBeenCalledTimes(1));
    expect(result.current.armedReply?.messageId).toBe('m2');
    expect(result.current.replyNotice).toEqual({ kind: 'armed', subject: row.subject });

    // Does NOT subscribe to per-message events (S2); keeps turn/session/inbox/auth signals.
    expect(capturedEvents?.onMessageNew).toBeUndefined();
    expect(capturedEvents?.onMessageUpdated).toBeUndefined();

    // Advance past the 250ms coalesce window and fire an authoritative turn/inbox update.
    await new Promise((resolve) => setTimeout(resolve, 260));
    act(() => {
      capturedEvents?.onTurnEnd?.({ session_id: 'ses_pm' });
      capturedEvents?.onInboxSessionUpdated?.({ session_id: 'ses_pm' } as never);
    });

    await waitFor(() => {
      expect(result.current.armedReply).toBeNull();
    });
    expect(result.current.replyNotice).toEqual({ kind: 'closed' });
    expect(sessionDraftReplyCache.read('ses_pm')).toBeNull();
    // Burst of two events coalesced into a single refetch.
    expect(mockApiFetch).toHaveBeenCalledTimes(2);
  });

  it('preserves the armed chip when an envelope list response is truncated and omits the ask', async () => {
    const row = makeRow();
    const otherRow = makeRow({ message_id: 'm99', subject: '另一件' });
    mockApiFetch
      .mockResolvedValueOnce(jsonResponse({ enabled: true, rows: [otherRow], truncated: true }))
      .mockResolvedValueOnce(jsonResponse({ enabled: true, rows: [otherRow], truncated: false }));

    const { result } = renderArmedReply(
      { sessionId: 'ses_pm', enabled: true, writable: true },
      { pathname: '/chat/ses_pm', search: '?msg=m2', state: createBoardReplyLocationState(row) },
    );

    await waitFor(() => expect(mockApiFetch).toHaveBeenCalledTimes(1));
    // Truncated list omitting m2 must NOT clear the armed chip or its draft cache.
    expect(result.current.armedReply?.messageId).toBe('m2');
    expect(sessionDraftReplyCache.read('ses_pm')?.messageId).toBe('m2');

    // A subsequent complete list (`truncated: false`) omitting m2 proves it closed and clears it.
    await new Promise((resolve) => setTimeout(resolve, 260));
    act(() => {
      capturedEvents?.onInboxSessionUpdated?.({ session_id: 'ses_pm' } as never);
    });
    await waitFor(() => expect(result.current.armedReply).toBeNull());
    expect(result.current.replyNotice).toEqual({ kind: 'closed' });
    expect(sessionDraftReplyCache.read('ses_pm')).toBeNull();
  });

  it('tracks operation_id reuse on retryable failure and resets on operation_conflict', async () => {
    const row = makeRow();
    mockApiFetch.mockResolvedValue(jsonResponse({ enabled: true, rows: [row], truncated: false }));

    const { result } = renderArmedReply(
      { sessionId: 'ses_pm', enabled: true, writable: true },
      { pathname: '/chat/ses_pm', search: '?msg=m2', state: createBoardReplyLocationState(row) },
    );

    let firstTicket: ReturnType<typeof result.current.beginBoundSend> = null;
    act(() => {
      firstTicket = result.current.beginBoundSend('写前四项');
    });
    expect(firstTicket).not.toBeNull();
    expect(result.current.armedReply).toBeNull();

    // Retryable failure restores the chip and preserves operation_id.
    act(() => {
      result.current.restoreBoundSend(firstTicket!);
    });
    expect(result.current.armedReply?.messageId).toBe('m2');

    let retryTicket: ReturnType<typeof result.current.beginBoundSend> = null;
    act(() => {
      retryTicket = result.current.beginBoundSend('写前四项');
    });
    expect(retryTicket!.operationId).toBe(firstTicket!.operationId);

    // 409 operation_conflict restores chip but resets operation_id for the next attempt.
    act(() => {
      result.current.restoreBoundSend(retryTicket!, { resetOperationId: true });
    });
    let afterConflictTicket: ReturnType<typeof result.current.beginBoundSend> = null;
    act(() => {
      afterConflictTicket = result.current.beginBoundSend('写前四项');
    });
    expect(afterConflictTicket!.operationId).not.toBe(firstTicket!.operationId);
  });

  it('re-verifies the armed chip immediately after a local dismiss or undo of the same ask (and ignores unrelated asks)', async () => {
    let dismissedM2 = false;
    let listTruncated = false;
    const m2 = makeRow({ message_id: 'm2', session_id: 'ses_pm', revision: 'rev_2' });
    const mOther = makeRow({ message_id: 'm_other', session_id: 'ses_other', revision: 'rev_other' });

    mockApiFetch.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url === '/api/inbox/envelopes') {
        return jsonResponse({
          enabled: true,
          rows: dismissedM2 ? [mOther] : [m2, mOther],
          truncated: listTruncated,
        });
      }
      if (url === '/api/inbox/envelopes/m_other/dismiss' && init?.method === 'POST') {
        return jsonResponse({ ok: true });
      }
      if (url === '/api/inbox/envelopes/m2/dismiss' && init?.method === 'POST') {
        dismissedM2 = true;
        return jsonResponse({ ok: true });
      }
      if (url === '/api/inbox/envelopes/m2/reopen' && init?.method === 'POST') {
        dismissedM2 = false;
        return jsonResponse({ ok: true });
      }
      return jsonResponse({ ok: true });
    });

    const { result } = renderHook(
      () => ({
        armed: useArmedReply({ sessionId: 'ses_pm', enabled: true, writable: true }),
        asks: useAsks({ enabled: true, replyHoldMs: 0 }),
      }),
      {
        wrapper: ({ children }: { children: React.ReactNode }) => (
          <MemoryRouter
            initialEntries={[
              { pathname: '/chat/ses_pm', search: '?msg=m2', state: createBoardReplyLocationState(m2) },
            ]}
          >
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
          </MemoryRouter>
        ),
      },
    );

    await waitFor(() => expect(result.current.asks.rows).toHaveLength(2));
    expect(result.current.armed.armedReply?.messageId).toBe('m2');

    // Wait past the 250 ms verify coalesce window, then dismiss an UNRELATED ask -> no verify for m2.
    await new Promise((resolve) => setTimeout(resolve, 260));
    const listCallsBeforeOther = mockApiFetch.mock.calls.filter(([u]) => u === '/api/inbox/envelopes').length;
    await act(async () => {
      await result.current.asks.dismiss('m_other', { animate: false });
    });
    expect(mockApiFetch.mock.calls.filter(([u]) => u === '/api/inbox/envelopes').length).toBe(
      listCallsBeforeOther,
    );
    expect(result.current.armed.armedReply?.messageId).toBe('m2');

    // Dismiss the SAME ask (`m2`) while list is truncated -> verify runs immediately, then undo re-verifies too.
    listTruncated = true;
    const listCallsBeforeDismiss = mockApiFetch.mock.calls.filter(([u]) => u === '/api/inbox/envelopes').length;
    await act(async () => {
      await result.current.asks.dismiss('m2', { animate: false });
    });
    await waitFor(() =>
      expect(mockApiFetch.mock.calls.filter(([u]) => u === '/api/inbox/envelopes').length).toBeGreaterThan(
        listCallsBeforeDismiss,
      ),
    );
    expect(result.current.armed.armedReply?.messageId).toBe('m2');

    // Wait past coalesce window, then undo (`reopen`) of the SAME ask (`m2`) -> triggers another verification!
    await new Promise((resolve) => setTimeout(resolve, 260));
    listTruncated = false;
    const listCallsBeforeUndo = mockApiFetch.mock.calls.filter(([u]) => u === '/api/inbox/envelopes').length;
    await act(async () => {
      await result.current.asks.undo();
    });
    await waitFor(() =>
      expect(mockApiFetch.mock.calls.filter(([u]) => u === '/api/inbox/envelopes').length).toBeGreaterThan(
        listCallsBeforeUndo,
      ),
    );
    expect(result.current.armed.armedReply?.messageId).toBe('m2');

    // Now dismiss `m2` with a complete list (`truncated: false`) -> clears the armed chip immediately without SSE.
    await new Promise((resolve) => setTimeout(resolve, 260));
    await act(async () => {
      await result.current.asks.dismiss('m2', { animate: false });
    });
    await waitFor(() => expect(result.current.armed.armedReply).toBeNull());
    expect(result.current.armed.replyNotice).toEqual({ kind: 'closed' });
  });

  it('auto-clears the closed replyNotice after 5 seconds and clears immediately via clearClosedNotice()', async () => {
    const row = makeRow();
    mockApiFetch.mockImplementation(async () =>
      jsonResponse({ enabled: true, rows: [], truncated: false }),
    );

    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    try {
      const { result } = renderArmedReply(
        { sessionId: 'ses_pm', enabled: true, writable: true },
        { pathname: '/chat/ses_pm', search: '?msg=m2', state: createBoardReplyLocationState(row) },
      );

      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(result.current.armedReply).toBeNull();
      expect(result.current.replyNotice).toEqual({ kind: 'closed' });

      // Still visible right before the 5-second timeout.
      act(() => {
        vi.advanceTimersByTime(REPLY_CLOSED_NOTICE_MS - 1);
      });
      expect(result.current.replyNotice).toEqual({ kind: 'closed' });

      // Leaves cleanly at 5 seconds.
      act(() => {
        vi.advanceTimersByTime(1);
      });
      expect(result.current.replyNotice).toBeNull();

      // Calling clearClosedNotice() before 5 seconds clears immediately.
      const second = renderArmedReply(
        { sessionId: 'ses_pm', enabled: true, writable: true },
        { pathname: '/chat/ses_pm', search: '?msg=m2', state: createBoardReplyLocationState(row) },
      );
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(second.result.current.replyNotice).toEqual({ kind: 'closed' });
      act(() => {
        second.result.current.clearClosedNotice();
      });
      expect(second.result.current.replyNotice).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it('keeps clearClosedNotice a zero-rerender no-op when the switch is off (no armed ask, no notice)', () => {
    let renderCount = 0;
    const { result } = renderHook(
      () => {
        renderCount += 1;
        return useArmedReply({ sessionId: 'ses_pm', enabled: false, writable: true });
      },
      {
        wrapper: ({ children }: { children: React.ReactNode }) => (
          <MemoryRouter initialEntries={['/chat/ses_pm']}>
            <Routes>
              <Route path="/chat/:sessionId" element={<>{children}</>} />
            </Routes>
          </MemoryRouter>
        ),
      },
    );

    const rendersBefore = renderCount;
    expect(result.current.armedReply).toBeNull();
    expect(result.current.replyNotice).toBeNull();

    act(() => {
      result.current.clearClosedNotice();
    });

    expect(renderCount).toBe(rendersBefore);
    expect(result.current.armedReply).toBeNull();
    expect(result.current.replyNotice).toBeNull();
    expect(mockApiFetch).not.toHaveBeenCalled();
  });
});
