// @vitest-environment jsdom
import { act, renderHook, waitFor } from '@testing-library/react';
import type * as React from 'react';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { WorkbenchEventHandlers } from '@/context/ApiContext';

import {
  createBoardReplyLocationState,
  sessionDraftReplyCache,
  useArmedReply,
  type EnvelopeRow,
  type UseArmedReplyOptions,
} from './index';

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
});
