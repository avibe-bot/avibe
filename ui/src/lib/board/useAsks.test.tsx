// @vitest-environment jsdom
import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { WorkbenchEventHandlers } from '@/context/ApiContext';

import type { EnvelopeRow } from './types';
import { scopeAsksResult, useAsks } from './useAsks';

const mockApiFetch = vi.hoisted(() => vi.fn());
const mockSendSessionMessage = vi.hoisted(() => vi.fn());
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
    sendSessionMessage: mockSendSessionMessage,
  }),
}));

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function row(overrides: Partial<EnvelopeRow> = {}): EnvelopeRow {
  return {
    message_id: 'msg_1',
    session_id: 'ses_1',
    session_title: 'Release signing',
    lane_bot_handle: 'pm',
    bot_handle: null,
    dispatched_by_session_id: null,
    dispatched_by_title: null,
    subject: 'Move the signing password to Protected',
    expects: 'reply',
    when: 'blocked',
    created_at: '2026-12-20T10:00:00Z',
    answered_at: null,
    buttons: ['Do it', 'Skip'],
    chosen: null,
    revision: 'rev_abc123',
    ...overrides,
  };
}

describe('useAsks', () => {
  beforeEach(() => {
    eventHandlers = null;
    mockApiFetch.mockReset();
    mockSendSessionMessage.mockReset();
    mockConnectWorkbenchEvents.mockClear();
    mockDisconnect.mockClear();
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
  });

  it('defaults to off when session-whiteboard is off and stays completely inert with zero requests and zero SSE subscriptions', () => {
    const defaultHook = renderHook(() => useAsks());
    expect(defaultHook.result.current.enabled).toBe(false);
    expect(defaultHook.result.current.rows).toEqual([]);
    expect(defaultHook.result.current.groups).toEqual([]);
    expect(mockApiFetch).not.toHaveBeenCalled();
    expect(mockConnectWorkbenchEvents).not.toHaveBeenCalled();
    defaultHook.unmount();

    const { result } = renderHook(() => useAsks({ enabled: false }));
    expect(result.current.enabled).toBe(false);
    expect(result.current.rows).toEqual([]);
    expect(result.current.groups).toEqual([]);
    expect(mockApiFetch).not.toHaveBeenCalled();
    expect(mockConnectWorkbenchEvents).not.toHaveBeenCalled();
  });

  it.each([
    ['404', jsonResponse({ error: 'not_found' }, 404)],
    ['403', jsonResponse({ error: 'forbidden' }, 403)],
    ['enabled:false', jsonResponse({ enabled: false, rows: [], truncated: false }, 200)],
  ])('treats %s from GET /api/inbox/envelopes as off and disconnects SSE', async (_label, response) => {
    mockApiFetch.mockResolvedValueOnce(response);

    const { result } = renderHook(() => useAsks({ enabled: true }));
    await waitFor(() => expect(mockDisconnect).toHaveBeenCalledTimes(1));

    expect(result.current.enabled).toBe(false);
    expect(result.current.rows).toEqual([]);
    expect(eventHandlers).toBeNull();
    expect(mockApiFetch).toHaveBeenCalledTimes(1);
  });

  it('treats a missing enabled field as on when rows arrive and preserves optional revision', async () => {
    mockApiFetch.mockResolvedValueOnce(jsonResponse({ rows: [row()], truncated: false }));

    const { result } = renderHook(() => useAsks({ botHandle: 'pm', enabled: true }));
    await waitFor(() => expect(result.current.enabled).toBe(true));

    expect(result.current.rows).toHaveLength(1);
    expect(result.current.rows[0]!.revision).toBe('rev_abc123');
    expect(result.current.groups.map((g) => g.tier)).toEqual(['blocked']);
    expect(result.current.counts.reply).toBe(1);
  });

  it('optimistically dismisses, records only the latest undo, and restores on undo', async () => {
    const r1 = row({ message_id: 'm1', subject: 'First ask', created_at: '2026-12-20T10:00:00Z' });
    const r2 = row({ message_id: 'm2', subject: 'Second ask', created_at: '2026-12-20T09:00:00Z' });
    mockApiFetch
      .mockResolvedValueOnce(jsonResponse({ enabled: true, rows: [r1, r2], truncated: false }))
      .mockResolvedValueOnce(jsonResponse({ ok: true }))
      .mockResolvedValueOnce(jsonResponse({ ok: true }))
      .mockResolvedValueOnce(jsonResponse({ ok: true }));

    const { result } = renderHook(() => useAsks({ enabled: true }));
    await waitFor(() => expect(result.current.rows).toHaveLength(2));

    await act(async () => {
      await result.current.dismiss('m1');
    });
    expect(result.current.rows.map((r) => r.message_id)).toEqual(['m2']);
    expect(result.current.lastDismissed?.message_id).toBe('m1');

    // A second dismiss replaces the undo line with the latest cleared row.
    await act(async () => {
      await result.current.dismiss('m2');
    });
    expect(result.current.rows).toEqual([]);
    expect(result.current.lastDismissed?.message_id).toBe('m2');

    // Undo restores m2 via POST .../reopen and clears the undo line.
    await act(async () => {
      await result.current.undo();
    });
    expect(result.current.rows.map((r) => r.message_id)).toEqual(['m2']);
    expect(result.current.lastDismissed).toBeNull();
    expect(mockApiFetch).toHaveBeenLastCalledWith('/api/inbox/envelopes/m2/reopen', { method: 'POST' });
  });

  it('rolls back an optimistic dismiss and sets actionError when POST .../dismiss fails', async () => {
    const r1 = row({ message_id: 'm1' });
    mockApiFetch
      .mockResolvedValueOnce(jsonResponse({ enabled: true, rows: [r1], truncated: false }))
      .mockResolvedValueOnce(jsonResponse({ code: 'internal_error' }, 500));

    const { result } = renderHook(() => useAsks({ enabled: true }));
    await waitFor(() => expect(result.current.rows).toHaveLength(1));

    let ok = true;
    await act(async () => {
      ok = await result.current.dismiss('m1');
    });
    expect(ok).toBe(false);
    expect(result.current.rows.map((r) => r.message_id)).toEqual(['m1']);
    expect(result.current.lastDismissed).toBeNull();
    expect(result.current.actionError).toEqual({ messageId: 'm1', action: 'dismiss' });
  });

  it('handles 409 author_closed on undo silently: row stays gone, undo line and error stay cleared', async () => {
    const r1 = row({ message_id: 'm1' });
    mockApiFetch
      .mockResolvedValueOnce(jsonResponse({ enabled: true, rows: [r1], truncated: false }))
      .mockResolvedValueOnce(jsonResponse({ ok: true }))
      .mockResolvedValueOnce(jsonResponse({ code: 'author_closed' }, 409));

    const { result } = renderHook(() => useAsks({ enabled: true }));
    await waitFor(() => expect(result.current.rows).toHaveLength(1));

    await act(async () => {
      await result.current.dismiss('m1');
    });
    expect(result.current.lastDismissed?.message_id).toBe('m1');

    let reopened = true;
    await act(async () => {
      reopened = await result.current.undo();
    });
    expect(reopened).toBe(false);
    expect(result.current.rows).toEqual([]);
    expect(result.current.lastDismissed).toBeNull();
    expect(result.current.actionError).toBeNull();
  });

  it('sets actionError and rolls back restore when undo POST .../reopen fails with 500', async () => {
    const r1 = row({ message_id: 'm1' });
    mockApiFetch
      .mockResolvedValueOnce(jsonResponse({ enabled: true, rows: [r1], truncated: false }))
      .mockResolvedValueOnce(jsonResponse({ ok: true }))
      .mockResolvedValueOnce(jsonResponse({ code: 'unavailable' }, 500));

    const { result } = renderHook(() => useAsks({ enabled: true }));
    await waitFor(() => expect(result.current.rows).toHaveLength(1));

    await act(async () => {
      await result.current.dismiss('m1');
    });
    await act(async () => {
      expect(await result.current.undo()).toBe(false);
    });
    expect(result.current.rows).toEqual([]);
    expect(result.current.lastDismissed?.message_id).toBe('m1');
    expect(result.current.actionError).toEqual({ messageId: 'm1', action: 'undo' });
  });

  it('serializes undo behind an in-flight dismiss and skips reopen if dismiss failed', async () => {
    const r1 = row({ message_id: 'm1' });
    let settleDismiss!: (res: Response) => void;
    const dismissPromise = new Promise<Response>((resolve) => {
      settleDismiss = resolve;
    });
    mockApiFetch
      .mockResolvedValueOnce(jsonResponse({ enabled: true, rows: [r1], truncated: false }))
      .mockReturnValueOnce(dismissPromise);

    const { result } = renderHook(() => useAsks({ enabled: true }));
    await waitFor(() => expect(result.current.rows).toHaveLength(1));

    let dismissDone: Promise<boolean>;
    let undoDone: Promise<boolean>;
    act(() => {
      dismissDone = result.current.dismiss('m1');
    });
    expect(result.current.rows).toEqual([]);

    act(() => {
      undoDone = result.current.undo();
    });
    expect(result.current.rows.map((r) => r.message_id)).toEqual(['m1']);
    expect(mockApiFetch).toHaveBeenCalledTimes(2);

    await act(async () => {
      settleDismiss(jsonResponse({ error: 'boom' }, 500));
      await dismissDone!;
      expect(await undoDone!).toBe(true);
    });
    expect(mockApiFetch).toHaveBeenCalledTimes(2);
    expect(result.current.rows.map((r) => r.message_id)).toEqual(['m1']);
  });

  it('tapping a button sends quick_reply_for with input_surface=board (no operation_id/revision), holds ~1 s, then moves to answered', async () => {
    vi.useFakeTimers();
    const r1 = row({ message_id: 'm1', session_id: 'ses_pm', when: 'today', buttons: ['做', '不做'], revision: 'rev_9' });
    mockApiFetch.mockResolvedValueOnce(jsonResponse({ enabled: true, rows: [r1], truncated: false }));
    mockSendSessionMessage.mockResolvedValueOnce({ id: 'u1' });

    const { result } = renderHook(() => useAsks({ enabled: true, replyHoldMs: 1000 }));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(result.current.enabled).toBe(true);

    await act(async () => {
      const ok = await result.current.answer('m1', '做');
      expect(ok).toBe(true);
    });

    expect(mockSendSessionMessage).toHaveBeenCalledExactlyOnceWith('ses_pm', {
      text: '做',
      metadata: { quick_reply_for: 'm1', input_surface: 'board' },
    });
    expect(result.current.groups).toHaveLength(1);
    expect(result.current.groups[0]!.tier).toBe('today');
    expect(result.current.groups[0]!.rows[0]!.chosen).toBe('做');
    expect(result.current.groups[0]!.rows[0]!.answered_at).toBeTruthy();
    expect(result.current.counts.reply).toBe(0);
    expect(result.current.counts.answered).toBe(1);

    act(() => {
      vi.advanceTimersByTime(1000);
    });
    expect(result.current.groups).toHaveLength(1);
    expect(result.current.groups[0]!.tier).toBe('answered');
    expect(result.current.rows).toHaveLength(1);
  });

  it('rolls back an optimistic button tap and sets actionError when sendSessionMessage fails', async () => {
    const r1 = row({ message_id: 'm1', when: 'today', buttons: ['做', '不做'] });
    mockApiFetch.mockResolvedValueOnce(jsonResponse({ enabled: true, rows: [r1], truncated: false }));
    mockSendSessionMessage.mockRejectedValueOnce(new Error('network down'));

    const { result } = renderHook(() => useAsks({ enabled: true, replyHoldMs: 1000 }));
    await waitFor(() => expect(result.current.enabled).toBe(true));

    await act(async () => {
      expect(await result.current.answer('m1', '做')).toBe(false);
    });
    expect(result.current.groups[0]!.tier).toBe('today');
    expect(result.current.groups[0]!.rows[0]!.answered_at).toBeNull();
    expect(result.current.groups[0]!.rows[0]!.chosen).toBeNull();
    expect(result.current.actionError).toEqual({ messageId: 'm1', action: 'answer' });
  });

  it('silently dismisses expects=read on openRow without showing undo, and leaves expects=reply open', async () => {
    const readRow = row({ message_id: 'r1', session_id: 'ses_rc', expects: 'read', when: 'whenever' });
    const replyRow = row({ message_id: 'q1', session_id: 'ses_pm', expects: 'reply', when: 'today' });
    mockApiFetch
      .mockResolvedValueOnce(jsonResponse({ enabled: true, rows: [readRow, replyRow], truncated: false }))
      .mockResolvedValueOnce(jsonResponse({ ok: true }));

    const { result } = renderHook(() => useAsks({ enabled: true }));
    await waitFor(() => expect(result.current.rows).toHaveLength(2));

    let replyUrl = '';
    act(() => {
      replyUrl = result.current.openRow(replyRow);
    });
    expect(replyUrl).toBe('/chat/ses_pm?msg=q1');
    expect(result.current.rows).toHaveLength(2);

    let readUrl = '';
    await act(async () => {
      readUrl = result.current.openRow(readRow);
      await Promise.resolve();
    });
    expect(readUrl).toBe('/chat/ses_rc?msg=r1');
    expect(result.current.rows.map((r) => r.message_id)).toEqual(['q1']);
    expect(result.current.lastDismissed).toBeNull();
    expect(mockApiFetch).toHaveBeenLastCalledWith('/api/inbox/envelopes/r1/dismiss', { method: 'POST' });
  });

  it('retries discovery on reconnect after an initial transient fetch failure', async () => {
    mockApiFetch
      .mockResolvedValueOnce(jsonResponse({ error: 'unavailable' }, 503))
      .mockResolvedValueOnce(jsonResponse({ enabled: true, rows: [row({ message_id: 'm_rec' })], truncated: false }));

    const { result } = renderHook(() => useAsks({ enabled: true }));
    await waitFor(() => expect(mockApiFetch).toHaveBeenCalledTimes(1));
    expect(result.current.enabled).toBe(false);

    act(() => {
      eventHandlers?.onConnected?.();
    });

    await waitFor(() => expect(result.current.enabled).toBe(true));
    expect(result.current.rows.map((r) => r.message_id)).toEqual(['m_rec']);
  });

  it('does not resurrect a completed dismissal when a pre-dismiss list read finishes late', async () => {
    const r1 = row({ message_id: 'm1', subject: 'Cleared ask' });
    const r2 = row({ message_id: 'm2', subject: 'Newer ask', created_at: '2026-12-20T11:00:00Z' });
    let resolveStaleRead!: (res: Response) => void;
    const staleReadPromise = new Promise<Response>((resolve) => {
      resolveStaleRead = resolve;
    });

    mockApiFetch
      .mockResolvedValueOnce(jsonResponse({ enabled: true, rows: [r1], truncated: false }))
      .mockReturnValueOnce(staleReadPromise)
      .mockResolvedValueOnce(jsonResponse({ ok: true }))
      .mockResolvedValueOnce(jsonResponse({ enabled: true, rows: [r2], truncated: false }));

    const { result } = renderHook(() => useAsks({ enabled: true }));
    await waitFor(() => expect(result.current.rows.map((r) => r.message_id)).toEqual(['m1']));

    act(() => {
      eventHandlers?.onInboxSessionUpdated?.({} as never);
    });
    expect(mockApiFetch).toHaveBeenCalledTimes(2);

    await act(async () => {
      expect(await result.current.dismiss('m1')).toBe(true);
    });
    expect(result.current.rows).toEqual([]);

    await act(async () => {
      resolveStaleRead(jsonResponse({ enabled: true, rows: [r1, r2], truncated: false }));
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(result.current.rows.map((r) => r.message_id)).toEqual(['m2']);

    await act(async () => {
      await result.current.refresh();
    });
    expect(result.current.rows.map((r) => r.message_id)).toEqual(['m2']);
  });

  it('reconciles with the server choice when sendSessionMessage returns already_answered', async () => {
    const r1 = row({ message_id: 'm1', session_id: 'ses_pm', when: 'today', buttons: ['Do it', 'Skip'] });
    const serverAnsweredAt = '2026-12-20T10:30:00Z';
    mockApiFetch
      .mockResolvedValueOnce(jsonResponse({ enabled: true, rows: [r1], truncated: false }))
      .mockResolvedValueOnce(
        jsonResponse({
          enabled: true,
          rows: [{ ...r1, answered_at: serverAnsweredAt, chosen: 'Skip' }],
          truncated: false,
        }),
      );
    mockSendSessionMessage.mockResolvedValueOnce({
      already_answered: true,
      answer: {
        operation_id: 'op_1',
        request_id: 'm1',
        outcome: 'already_handled',
        choice: 'Skip',
        answer_kind: 'choice',
        delivery_id: 'del_1',
      },
    });

    const { result } = renderHook(() => useAsks({ enabled: true, replyHoldMs: 1000 }));
    await waitFor(() => expect(result.current.enabled).toBe(true));

    let accepted = true;
    await act(async () => {
      accepted = await result.current.answer('m1', 'Do it');
    });

    expect(accepted).toBe(false);
    expect(result.current.groups).toHaveLength(1);
    expect(result.current.groups[0]!.tier).toBe('answered');
    expect(result.current.rows[0]!.chosen).toBe('Skip');
    await waitFor(() => expect(result.current.rows[0]!.answered_at).toBe(serverAnsweredAt));
  });

  it('clears optimistic chosen label when already_answered reports a prior text reply', async () => {
    const r1 = row({ message_id: 'm1', session_id: 'ses_pm', when: 'today', buttons: ['Do it', 'Skip'] });
    mockApiFetch
      .mockResolvedValueOnce(jsonResponse({ enabled: true, rows: [r1], truncated: false }))
      .mockResolvedValueOnce(
        jsonResponse({
          enabled: true,
          rows: [{ ...r1, answered_at: '2026-12-20T10:30:00Z', chosen: null }],
          truncated: false,
        }),
      );
    mockSendSessionMessage.mockResolvedValueOnce({
      already_answered: true,
      answer: {
        operation_id: 'op_1',
        request_id: 'm1',
        outcome: 'already_handled',
        choice: null,
        answer_kind: 'text',
        delivery_id: 'del_1',
      },
    });

    const { result } = renderHook(() => useAsks({ enabled: true, replyHoldMs: 1000 }));
    await waitFor(() => expect(result.current.enabled).toBe(true));

    await act(async () => {
      expect(await result.current.answer('m1', 'Do it')).toBe(false);
    });

    expect(result.current.groups[0]!.tier).toBe('answered');
    expect(result.current.rows[0]!.chosen).toBeNull();
  });

  it('keeps an optimistically restored row protected while reopen is in flight and against pre-reopen reads', async () => {
    const r1 = row({ message_id: 'm1', subject: 'Restored ask' });
    const r2 = row({ message_id: 'm2', subject: 'Other ask', created_at: '2026-12-20T11:00:00Z' });
    let resolveInFlightRead!: (res: Response) => void;
    const inFlightRead = new Promise<Response>((resolve) => {
      resolveInFlightRead = resolve;
    });
    let resolveReopen!: (res: Response) => void;
    const reopenPromise = new Promise<Response>((resolve) => {
      resolveReopen = resolve;
    });

    mockApiFetch
      .mockResolvedValueOnce(jsonResponse({ enabled: true, rows: [r1, r2], truncated: false }))
      .mockResolvedValueOnce(jsonResponse({ ok: true }))
      .mockReturnValueOnce(inFlightRead)
      .mockReturnValueOnce(reopenPromise)
      .mockResolvedValueOnce(jsonResponse({ enabled: true, rows: [r2], truncated: false }));

    const { result } = renderHook(() => useAsks({ enabled: true }));
    await waitFor(() => expect(result.current.rows.map((r) => r.message_id)).toEqual(['m1', 'm2']));

    await act(async () => {
      expect(await result.current.dismiss('m1')).toBe(true);
    });
    expect(result.current.rows.map((r) => r.message_id)).toEqual(['m2']);

    act(() => {
      eventHandlers?.onInboxSessionUpdated?.({} as never);
    });

    let undoPromise!: Promise<boolean>;
    act(() => {
      undoPromise = result.current.undo();
    });
    expect(result.current.rows.map((r) => r.message_id)).toEqual(['m1', 'm2']);

    await act(async () => {
      resolveInFlightRead(jsonResponse({ enabled: true, rows: [r2], truncated: false }));
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(result.current.groups[0]!.rows.map((r) => r.message_id)).toEqual(['m2', 'm1']);

    await act(async () => {
      eventHandlers?.onInboxSessionUpdated?.({} as never);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(result.current.groups[0]!.rows.map((r) => r.message_id)).toEqual(['m2', 'm1']);

    await act(async () => {
      resolveReopen(jsonResponse({ ok: true }));
      expect(await undoPromise).toBe(true);
    });
    expect(result.current.groups[0]!.rows.map((r) => r.message_id)).toEqual(['m2', 'm1']);
  });

  it('serializes a second dismissal behind an in-flight reopen so reopen cannot leave the row open on the server', async () => {
    const r1 = row({ message_id: 'm1', subject: 'Toggle ask' });
    let resolveReopen!: (res: Response) => void;
    const reopenPromise = new Promise<Response>((resolve) => {
      resolveReopen = resolve;
    });

    mockApiFetch
      .mockResolvedValueOnce(jsonResponse({ enabled: true, rows: [r1], truncated: false })) // GET
      .mockResolvedValueOnce(jsonResponse({ ok: true })) // 1st dismiss
      .mockReturnValueOnce(reopenPromise) // undo -> reopen (pending)
      .mockResolvedValueOnce(jsonResponse({ ok: true })); // 2nd dismiss (must wait for reopen)

    const { result } = renderHook(() => useAsks({ enabled: true }));
    await waitFor(() => expect(result.current.rows.map((r) => r.message_id)).toEqual(['m1']));

    await act(async () => {
      expect(await result.current.dismiss('m1')).toBe(true);
    });

    // Click Undo (reopen POST is now in flight).
    let undoDone!: Promise<boolean>;
    act(() => {
      undoDone = result.current.undo();
    });
    expect(result.current.rows.map((r) => r.message_id)).toEqual(['m1']);
    expect(mockApiFetch).toHaveBeenCalledTimes(3);
    expect(mockApiFetch).toHaveBeenLastCalledWith('/api/inbox/envelopes/m1/reopen', { method: 'POST' });

    // Before reopen completes, user dismisses m1 again.
    let secondDismissDone!: Promise<boolean>;
    act(() => {
      secondDismissDone = result.current.dismiss('m1');
    });
    expect(result.current.rows).toEqual([]);
    // Second dismiss MUST wait for the in-flight reopen before sending POST .../dismiss.
    expect(mockApiFetch).toHaveBeenCalledTimes(3);

    await act(async () => {
      resolveReopen(jsonResponse({ ok: true }));
      await undoDone;
      expect(await secondDismissDone).toBe(true);
    });
    expect(mockApiFetch).toHaveBeenCalledTimes(4);
    expect(mockApiFetch).toHaveBeenLastCalledWith('/api/inbox/envelopes/m1/dismiss', { method: 'POST' });
    expect(result.current.rows).toEqual([]);
  });

  it('scopes useAsks({ botHandle: null }) and scopeAsksResult(asks, null) strictly to null-lane asks', async () => {
    const pmRow = row({ message_id: 'm_pm', lane_bot_handle: 'pm', bot_handle: null, subject: 'PM ask' });
    const nullRow = row({
      message_id: 'm_null',
      lane_bot_handle: null,
      bot_handle: null,
      session_title: 'CDN purge',
      subject: 'Null-lane ask',
    });
    mockApiFetch
      .mockResolvedValueOnce(jsonResponse({ enabled: true, rows: [pmRow, nullRow], truncated: false }))
      .mockResolvedValueOnce(jsonResponse({ ok: true }));

    // Unscoped hook receives both; scopeAsksResult(asks, null) keeps only the null-lane ask.
    const { result: allResult } = renderHook(() => useAsks({ enabled: true }));
    await waitFor(() => expect(allResult.current.rows).toHaveLength(2));

    const scopedNull = scopeAsksResult(allResult.current, null);
    expect(scopedNull.rows.map((r) => r.message_id)).toEqual(['m_null']);
    expect(scopedNull.groups.flatMap((g) => g.rows.map((r) => r.message_id))).toEqual(['m_null']);
    expect(scopedNull.counts.reply).toBe(1);

    // Dismissing the null-lane ask exposes lastDismissed only to null-lane scope, not pm scope.
    await act(async () => {
      expect(await allResult.current.dismiss('m_null')).toBe(true);
    });
    expect(scopeAsksResult(allResult.current, null).lastDismissed?.message_id).toBe('m_null');
    expect(scopeAsksResult(allResult.current, 'pm').lastDismissed).toBeNull();

    // Direct useAsks({ botHandle: null }) also returns only null-lane rows.
    mockApiFetch.mockResolvedValueOnce(
      jsonResponse({ enabled: true, rows: [pmRow, nullRow], truncated: false }),
    );
    const { result: nullResult } = renderHook(() => useAsks({ botHandle: null, enabled: true }));
    await waitFor(() => expect(nullResult.current.enabled).toBe(true));
    expect(nullResult.current.rows.map((r) => r.message_id)).toEqual(['m_null']);
  });
});
